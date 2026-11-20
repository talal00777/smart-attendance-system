"""Atomic checkpoint verification and deterministic attendance derivation."""
from datetime import datetime, timezone
import io
import json
import math

from flask import Blueprint, current_app, g, jsonify
import qrcode
import qrcode.image.svg
from webauthn import options_to_json

from attendance.checkpoints import (AcceptedAttemptTiming, CheckpointStage, CheckpointWindow,
                                   QrValidity, TimingReason, check_redemption_timing)
from attendance.geo import haversine_m
from .auth import auth_options, verify_assertion
from .common import ApiError, audit, body, digest, limited, now, require_user, session_access, text, uid
from .db import get_db, transaction, dialect_sql

attendance_api = Blueprint('v3_attendance', __name__, url_prefix='/api/v3')


def instant(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc)


def window_model(row):
    return CheckpointWindow(row['session_id'], row['id'], CheckpointStage(row['stage']),
                            instant(row['opens_at']), instant(row['closes_at']))


def assess_attendance(db, user_id, session_id):
    """Return (view, needs_persistence) without modifying any evidence."""
    old = db.execute('SELECT * FROM attendance WHERE user_id=? AND session_id=?', (user_id, session_id)).fetchone()
    stages = {row['stage'] for row in db.execute('SELECT stage FROM checkpoints WHERE user_id=? AND session_id=?',
                                                (user_id, session_id))}
    if old and old['locked']:
        return {'state': old['state'], 'timing': old['timing'], 'checkpoints': sorted(stages), 'confirmed': True}, False
    stamp = now()
    review = db.execute('SELECT 1 FROM review_requests WHERE user_id=? AND session_id=? AND open=1',
                        (user_id, session_id)).fetchone() is not None
    failures = db.execute('''SELECT stage, MAX(CASE WHEN status='OPEN' AND deadline<=? THEN 1 ELSE 0 END) AS expired
        FROM attempts WHERE user_id=? AND session_id=? AND (review_required=1 OR (status='OPEN' AND deadline<=?))
        GROUP BY stage''', (stamp, user_id, session_id, stamp)).fetchall()
    review = review or any(row['stage'] not in stages for row in failures)
    session = db.execute('SELECT cancelled FROM class_sessions WHERE id=?', (session_id,)).fetchone()
    if session['cancelled'] and stages:
        review = True
    pending = db.execute('''SELECT 1 FROM windows WHERE session_id=? AND stage='START'
        AND cancelled=0 AND closed_at IS NULL AND closes_at>?''', (session_id, stamp)).fetchone()
    pending = pending or db.execute('''SELECT 1 FROM attempts a JOIN windows w ON w.id=a.window_id
        WHERE a.user_id=? AND a.session_id=? AND a.stage='START' AND a.status='OPEN'
        AND a.deadline>? AND w.cancelled=0''', (user_id, session_id, stamp)).fetchone()
    state, timing = None, None
    if review:
        state = 'PENDING_REVIEW'
    elif 'END' in stages:
        if 'START' in stages:
            state, timing = 'PRESENT', 'ON_TIME'
        elif not pending:
            state, timing = 'PRESENT', 'LATE'
    result = {'state': state, 'timing': timing, 'checkpoints': sorted(stages), 'confirmed': state == 'PRESENT'}
    changed = (state is not None if old is None else (old['state'], old['timing'], bool(old['locked'])) != (state, timing, state == 'PRESENT'))
    return result, changed or any(row['expired'] for row in failures)


def derive(db, user_id, session_id):
    """Recompute under the caller's write transaction; never persist a stale preview."""
    result, changed = assess_attendance(db, user_id, session_id)
    if not changed:
        return result
    stamp = now()
    db.execute("""UPDATE attempts SET status='EXPIRED',outcome='VERIFICATION_FAILED',review_required=1
        WHERE user_id=? AND session_id=? AND status='OPEN' AND deadline<=?""", (user_id, session_id, stamp))
    db.execute('''INSERT INTO attendance VALUES(?,?,?,?,?,?)
        ON CONFLICT(user_id,session_id) DO UPDATE SET state=excluded.state,timing=excluded.timing,
        locked=excluded.locked,updated_at=excluded.updated_at''',
        (user_id, session_id, result['state'], result['timing'], int(result['confirmed']), stamp))
    return result


def location_outcome(data, boundary):
    if not isinstance(data, dict):
        return 'UNAVAILABLE'
    values = [data.get(key) for key in ('latitude', 'longitude', 'accuracy_m')]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
        return 'UNAVAILABLE'
    lat, lon, accuracy = values
    if not (-90 <= lat <= 90 and -180 <= lon <= 180 and 0 < accuracy <= boundary['accuracy_limit_m']):
        return 'UNAVAILABLE'
    distance = haversine_m(boundary['latitude'], boundary['longitude'], lat, lon)
    if distance + accuracy <= boundary['radius_m']:
        return 'INSIDE'
    if distance - accuracy > boundary['radius_m']:
        return 'OUTSIDE'
    return 'UNCERTAIN'


@attendance_api.get('/windows/<window_id>/qr')
@require_user('professor', 'admin')
def qr(window_id):
    with transaction() as db:
        window = db.execute('SELECT * FROM windows WHERE id=?', (window_id,)).fetchone()
        if window is None:
            raise ApiError('Checkpoint not found.', 404, 'NOT_FOUND')
        session = session_access(window['session_id'], manage=True)
        window = db.execute('SELECT * FROM windows WHERE id=?', (window_id,)).fetchone()
        stamp = now()
        model = window_model(window)
        if session['cancelled'] or session['archived_at'] is not None or window['cancelled'] or window['closed_at'] is not None or not model.accepts_at(instant(stamp)):
            raise ApiError('This checkpoint is not accepting scans.', 409, 'WINDOW_CLOSED')
        QrValidity.for_window(model, instant(stamp))
        # Preserve the original server timestamp's precision at the SQL boundary:
        # datetime round-tripping could otherwise turn five seconds into 5s+1us.
        expires_at = min(stamp + 5, window['closes_at'])
        token = uid()
        db.execute('INSERT INTO qr_tokens VALUES(?,?,?,?)',
                   (digest(token), window_id, stamp, expires_at))
    payload = 'SAT3:' + token
    image = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage, border=4)
    stream = io.BytesIO()
    image.save(stream)
    return jsonify({'payload': payload, 'svg': stream.getvalue().decode(),
                    'expires_at': expires_at, 'server_time': now()})


@attendance_api.post('/attempts')
@require_user('student')
def redeem():
    limited('redeem', g.user['id'], current_app.config['REDEEM_RATE_LIMIT'])
    data = body()
    token = text(data, 'qr', 200)
    if token.startswith('SAT3:'):
        token = token[5:]
    with transaction() as db:
        token_row = db.execute('SELECT * FROM qr_tokens WHERE hash=?', (digest(token),)).fetchone()
        if token_row is None:
            raise ApiError('QR is invalid. Scan the current display.', 400, 'INVALID_QR')
        window = db.execute('SELECT * FROM windows WHERE id=?', (token_row['window_id'],)).fetchone()
        session = session_access(window['session_id'])
        window = db.execute('SELECT * FROM windows WHERE id=?', (token_row['window_id'],)).fetchone()
        if session['archived_at'] is not None:
            raise ApiError('This session is archived.', 409, 'SESSION_ARCHIVED')
        stamp = now()
        validity = QrValidity(window['session_id'], window['id'], CheckpointStage(window['stage']),
                              instant(token_row['issued_at']), instant(token_row['expires_at']))
        reason = check_redemption_timing(window_model(window), validity, instant(stamp),
                                         revoked=bool(window['cancelled'] or session['cancelled']))
        if (reason != TimingReason.ACCEPTABLE or window['closed_at'] is not None
                or not token_row['issued_at'] <= stamp < token_row['expires_at']):
            raise ApiError('QR expired or checkpoint closed. Scan again if it is open.', 409, 'QR_EXPIRED')
        boundary = db.execute(dialect_sql('SELECT * FROM boundaries ORDER BY created_at DESC,rowid DESC LIMIT 1',
                                          'SELECT * FROM boundaries ORDER BY created_at DESC,sequence DESC LIMIT 1')).fetchone()
        if boundary is None:
            raise ApiError('A campus boundary must be configured by an administrator.', 409, 'CONFIG_REQUIRED')
        existing = db.execute('''SELECT * FROM attempts WHERE user_id=? AND window_id=? AND login_hash=?
            AND status='OPEN' AND deadline>? ORDER BY accepted_at DESC LIMIT 1''',
            (g.user['id'], window['id'], g.user['login_hash'], stamp)).fetchone()
        if existing:
            identifier, accepted_at, deadline = existing['id'], existing['accepted_at'], existing['deadline']
            options = auth_options(db, g.user['id'], bytes(existing['challenge']), max(1, int((deadline-stamp)*1000)))
        else:
            options = auth_options(db, g.user['id'])
            identifier, accepted_at, deadline = uid(), stamp, stamp+60
            db.execute('''INSERT INTO attempts(id,user_id,session_id,window_id,stage,login_hash,boundary_id,
                accepted_at,deadline,challenge) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                (identifier, g.user['id'], window['session_id'], window['id'], window['stage'],
                 g.user['login_hash'], boundary['id'], stamp, deadline, options.challenge))
    return jsonify({'attempt_id': identifier, 'session_id': window['session_id'], 'stage': window['stage'],
                    'accepted_at': accepted_at, 'deadline': deadline, 'server_time': now(),
                    'options': json.loads(options_to_json(options))})


def owned_attempt(db, attempt_id):
    if db.execute('SELECT 1 FROM login_sessions WHERE hash=? AND expires_at>?',
                  (g.user['login_hash'], now())).fetchone() is None:
        raise ApiError('Login session expired or revoked.', 401, 'AUTH_REQUIRED')
    attempt = db.execute('SELECT * FROM attempts WHERE id=?', (attempt_id,)).fetchone()
    if attempt is None or attempt['user_id'] != g.user['id'] or attempt['login_hash'] != g.user['login_hash']:
        raise ApiError('Attempt not found in this login session.', 404, 'NOT_FOUND')
    session_access(attempt['session_id'])
    return attempt


@attendance_api.get('/attempts/<attempt_id>')
@require_user('student')
def attempt_status(attempt_id):
    with transaction() as db:
        attempt = owned_attempt(db, attempt_id)
        status = attempt['status']
        if status == 'OPEN' and now() >= attempt['deadline']:
            status = 'EXPIRED'
        return jsonify({'status': status, 'outcome': attempt['outcome'], 'deadline': attempt['deadline'],
                        'attendance': derive(db, g.user['id'], attempt['session_id'])})


@attendance_api.post('/attempts/<attempt_id>/complete')
@require_user('student')
def complete(attempt_id):
    limited('complete', g.user['id'], current_app.config['REDEEM_RATE_LIMIT'])
    data = body()
    with transaction() as db:
        attempt = owned_attempt(db, attempt_id)
        if attempt['status'] == 'SUCCEEDED':
            return jsonify({'ok': True, 'duplicate': True, 'attendance': derive(db, g.user['id'], attempt['session_id'])})
        if attempt['status'] != 'OPEN':
            raise ApiError('Attempt is closed. Rescan an open checkpoint or request review.', 409, 'ATTEMPT_CLOSED')
        window = db.execute('SELECT * FROM windows WHERE id=?', (attempt['window_id'],)).fetchone()
        session = db.execute('SELECT * FROM class_sessions WHERE id=?', (attempt['session_id'],)).fetchone()
        timing = AcceptedAttemptTiming(instant(attempt['accepted_at']))
        reason = timing.check_completion(instant(now()), cancelled=bool(window['cancelled'] or session['cancelled']))
        if reason != TimingReason.ACCEPTABLE or now() >= attempt['deadline']:
            status = 'CANCELLED' if reason == TimingReason.CANCELLED else 'EXPIRED'
            db.execute("UPDATE attempts SET status=?,outcome='VERIFICATION_FAILED',review_required=1 WHERE id=?",
                       (status, attempt_id))
            return jsonify({'state': 'VERIFICATION_FAILED', 'message': 'Attempt expired or cancelled. No absence was created.',
                            'attendance': derive(db, g.user['id'], attempt['session_id'])}), 422
        verify_assertion(db, data.get('credential'), bytes(attempt['challenge']), g.user['id'])
        boundary = db.execute('SELECT * FROM boundaries WHERE id=?', (attempt['boundary_id'],)).fetchone()
        result = location_outcome(data.get('location'), boundary)
        stamp = now()
        if db.execute('SELECT 1 FROM login_sessions WHERE hash=? AND expires_at>?',
                      (g.user['login_hash'], stamp)).fetchone() is None:
            raise ApiError('Login session expired before completion.', 401, 'AUTH_REQUIRED')
        if timing.check_completion(instant(stamp)) != TimingReason.ACCEPTABLE or stamp >= attempt['deadline']:
            # Roll back credential counter as well: verification did not commit in time.
            raise ApiError('Verification did not finish within 60 seconds. Rescan or request review.', 422, 'VERIFICATION_FAILED')
        if result != 'INSIDE':
            outcome = {'UNAVAILABLE': 'VERIFICATION_FAILED', 'UNCERTAIN': 'PENDING_REVIEW', 'OUTSIDE': 'OUTSIDE_GEOFENCE'}[result]
            db.execute('''UPDATE attempts SET status='FAILED',outcome=?,geofence_result=?,review_required=?,completed_at=?
                WHERE id=?''', (outcome, result, int(result != 'OUTSIDE'), stamp, attempt_id))
            return jsonify({'state': outcome, 'message': 'Location was not confirmed. No absence was created; rescan or request review.',
                            'attendance': derive(db, g.user['id'], attempt['session_id'])}), (202 if result == 'UNCERTAIN' else 422)
        db.execute('''INSERT INTO checkpoints VALUES(?,?,?,?,?,?,'INSIDE') ON CONFLICT(user_id,session_id,stage) DO NOTHING''',
                   (g.user['id'], attempt['session_id'], attempt['stage'], attempt_id, attempt['accepted_at'], stamp))
        db.execute("UPDATE attempts SET status='SUCCEEDED',outcome='VERIFIED',geofence_result='INSIDE',completed_at=? WHERE id=?",
                   (stamp, attempt_id))
        audit(db, g.user['id'], 'CHECKPOINT_VERIFIED', attempt['session_id'], {'stage': attempt['stage']})
        result = derive(db, g.user['id'], attempt['session_id'])
    return jsonify({'ok': True, 'attendance': result})


@attendance_api.post('/attempts/<attempt_id>/failure')
@require_user('student')
def report_failure(attempt_id):
    """Record a failed attempt for review without granting attendance."""
    with transaction() as db:
        attempt = owned_attempt(db, attempt_id)
        if attempt['status'] == 'OPEN':
            db.execute("UPDATE attempts SET status='FAILED',outcome='VERIFICATION_FAILED',review_required=1 WHERE id=?", (attempt_id,))
        return jsonify({'attendance': derive(db, g.user['id'], attempt['session_id'])})
