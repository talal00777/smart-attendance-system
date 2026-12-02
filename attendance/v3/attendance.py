"""Atomic checkpoint verification and deterministic attendance derivation."""
from collections import defaultdict
from datetime import datetime, timezone
import io
import json

from flask import Blueprint, current_app, g, jsonify
import qrcode
import qrcode.image.svg
from webauthn import options_to_json

from attendance.checkpoints import (AcceptedAttemptTiming, CheckpointStage, CheckpointWindow,
                                   QrValidity, TimingReason, check_redemption_timing)
from attendance.geo import evaluate_geofence, evaluate_polygon_geofence
from .audit_events import CHECKPOINT_VERIFIED, IN_PERSON_VERIFIED
from .auth import auth_options, verify_assertion
from .academics import session_course_open
from .common import ApiError, audit, body, digest, limited, now, require_user, session_access, text, uid
from .db import transaction, dialect_sql

attendance_api = Blueprint('v3_attendance', __name__, url_prefix='/api/v3')

_BATCH_CHUNK_SIZE = 400


def _chunks(items, size):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def instant(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc)


def window_model(row):
    return CheckpointWindow(row['session_id'], row['id'], CheckpointStage(row['stage']),
                            instant(row['opens_at']), instant(row['closes_at']))


def _evaluate_attendance_state(old, crypto_stages, in_person_stages, has_open_review, failed_stages, session_cancelled, pending_start, has_expired_attempt):
    stages = crypto_stages | in_person_stages
    if old and old['locked']:
        confirmed = old['state'] in ('PRESENT', 'ABSENT')
        return {'state': old['state'], 'timing': old['timing'], 'checkpoints': sorted(stages),
                'in_person_stages': sorted(in_person_stages), 'confirmed': confirmed}, False
    review = has_open_review or any(stage not in stages for stage in failed_stages)
    if session_cancelled and stages:
        review = True
    state, timing = None, None
    if review:
        state = 'PENDING_REVIEW'
    elif 'END' in stages:
        if 'START' in stages:
            state, timing = 'PRESENT', 'ON_TIME'
        elif not pending_start:
            state, timing = 'PRESENT', 'LATE'
    result = {'state': state, 'timing': timing, 'checkpoints': sorted(stages),
              'in_person_stages': sorted(in_person_stages), 'confirmed': state == 'PRESENT'}
    changed = (state is not None if old is None else (old['state'], old['timing'], bool(old['locked'])) != (state, timing, state == 'PRESENT'))
    return result, changed or has_expired_attempt


def assess_attendance(db, user_id, session_id, stamp=None):
    """Return (view, needs_persistence) without modifying any evidence."""
    old = db.execute('SELECT * FROM attendance WHERE user_id=? AND session_id=?', (user_id, session_id)).fetchone()
    crypto_stages = {row['stage'] for row in db.execute('SELECT stage FROM checkpoints WHERE user_id=? AND session_id=?',
                                                        (user_id, session_id))}
    in_person_stages = {row['stage'] for row in db.execute('SELECT stage FROM in_person_verifications WHERE user_id=? AND session_id=?',
                                                           (user_id, session_id))}
    if old and old['locked']:
        return {'state': old['state'], 'timing': old['timing'], 'checkpoints': sorted(crypto_stages | in_person_stages),
                'in_person_stages': sorted(in_person_stages), 'confirmed': old['state'] in ('PRESENT', 'ABSENT')}, False
    stamp = now() if stamp is None else stamp
    review = db.execute('SELECT 1 FROM review_requests WHERE user_id=? AND session_id=? AND open=1',
                        (user_id, session_id)).fetchone() is not None
    failures = db.execute('''SELECT stage, MAX(CASE WHEN status='OPEN' AND deadline<=? THEN 1 ELSE 0 END) AS expired
        FROM attempts WHERE user_id=? AND session_id=? AND (review_required=1 OR (status='OPEN' AND deadline<=?))
        GROUP BY stage''', (stamp, user_id, session_id, stamp)).fetchall()
    session = db.execute('SELECT cancelled FROM class_sessions WHERE id=?', (session_id,)).fetchone()
    pending = db.execute('''SELECT 1 FROM windows WHERE session_id=? AND stage='START'
        AND cancelled=0 AND closed_at IS NULL AND closes_at>?''', (session_id, stamp)).fetchone() is not None
    pending = pending or db.execute('''SELECT 1 FROM attempts a JOIN windows w ON w.id=a.window_id
        WHERE a.user_id=? AND a.session_id=? AND a.stage='START' AND a.status='OPEN'
        AND a.deadline>? AND w.cancelled=0''', (user_id, session_id, stamp)).fetchone() is not None
    return _evaluate_attendance_state(
        old, crypto_stages, in_person_stages, review, [row['stage'] for row in failures], bool(session['cancelled']),
        pending, any(row['expired'] for row in failures),
    )


def assess_attendance_batch(db, pairs, stamp=None):
    """Batch-evaluate attendance for many (user_id, session_id) pairs without N+1 queries."""
    if not pairs:
        return {}
    stamp = now() if stamp is None else stamp
    unique_pairs = list(dict.fromkeys(pairs))
    user_ids = sorted({uid for uid, _ in unique_pairs})
    session_ids = sorted({sid for _, sid in unique_pairs})
    old_map = {}
    stage_map = defaultdict(set)
    in_person_map = defaultdict(set)
    open_reviews = set()
    failed_stages = defaultdict(list)
    expired_pairs = set()
    cancelled_map = {}
    open_start_sessions = set()
    open_start_attempts = set()

    for s_chunk in _chunks(session_ids, _BATCH_CHUNK_SIZE):
        s_ph = ','.join('?' for _ in s_chunk)
        for r in db.execute(f'SELECT id,cancelled FROM class_sessions WHERE id IN ({s_ph})', s_chunk):
            cancelled_map[r['id']] = bool(r['cancelled'])
        for r in db.execute(
            f"SELECT DISTINCT session_id FROM windows WHERE session_id IN ({s_ph}) AND stage='START' AND cancelled=0 AND closed_at IS NULL AND closes_at>?",
            (*s_chunk, stamp),
        ):
            open_start_sessions.add(r['session_id'])

    sessions_by_user = defaultdict(set)
    for uid_val, sid_val in unique_pairs:
        sessions_by_user[uid_val].add(sid_val)

    for u_chunk in _chunks(user_ids, _BATCH_CHUNK_SIZE):
        u_ph = ','.join('?' for _ in u_chunk)
        relevant_sessions = sorted({sid for u in u_chunk for sid in sessions_by_user[u]})
        for s_chunk in _chunks(relevant_sessions, _BATCH_CHUNK_SIZE):
            s_ph = ','.join('?' for _ in s_chunk)
            us_args = (*u_chunk, *s_chunk)
            for r in db.execute(
                f'SELECT * FROM attendance WHERE user_id IN ({u_ph}) AND session_id IN ({s_ph})',
                us_args,
            ):
                old_map[(r['user_id'], r['session_id'])] = r
            for r in db.execute(
                f'SELECT user_id,session_id,stage FROM checkpoints WHERE user_id IN ({u_ph}) AND session_id IN ({s_ph})',
                us_args,
            ):
                stage_map[(r['user_id'], r['session_id'])].add(r['stage'])
            for r in db.execute(
                f'SELECT user_id,session_id,stage FROM in_person_verifications WHERE user_id IN ({u_ph}) AND session_id IN ({s_ph})',
                us_args,
            ):
                in_person_map[(r['user_id'], r['session_id'])].add(r['stage'])
            for r in db.execute(
                f'SELECT user_id,session_id FROM review_requests WHERE open=1 AND user_id IN ({u_ph}) AND session_id IN ({s_ph})',
                us_args,
            ):
                open_reviews.add((r['user_id'], r['session_id']))
            for r in db.execute(
                f'''SELECT user_id,session_id,stage,MAX(CASE WHEN status='OPEN' AND deadline<=? THEN 1 ELSE 0 END) AS expired
                    FROM attempts WHERE user_id IN ({u_ph}) AND session_id IN ({s_ph}) AND (review_required=1 OR (status='OPEN' AND deadline<=?))
                    GROUP BY user_id,session_id,stage''',
                (stamp, *u_chunk, *s_chunk, stamp),
            ):
                pair = (r['user_id'], r['session_id'])
                failed_stages[pair].append(r['stage'])
                if r['expired']:
                    expired_pairs.add(pair)
            for r in db.execute(
                f'''SELECT DISTINCT a.user_id,a.session_id FROM attempts a JOIN windows w ON w.id=a.window_id
                    WHERE a.user_id IN ({u_ph}) AND a.session_id IN ({s_ph}) AND a.stage='START' AND a.status='OPEN' AND a.deadline>? AND w.cancelled=0''',
                (*u_chunk, *s_chunk, stamp),
            ):
                open_start_attempts.add((r['user_id'], r['session_id']))

    results = {}
    for pair in unique_pairs:
        uid_val, sid_val = pair
        results[pair] = _evaluate_attendance_state(
            old_map.get(pair), stage_map[pair], in_person_map[pair], pair in open_reviews, failed_stages[pair],
            cancelled_map.get(sid_val, False), sid_val in open_start_sessions or pair in open_start_attempts,
            pair in expired_pairs,
        )
    return results


def derive(db, user_id, session_id, stamp=None):
    """Recompute under the caller's write transaction; never persist a stale preview."""
    stamp = now() if stamp is None else stamp
    result, changed = assess_attendance(db, user_id, session_id, stamp=stamp)
    if not changed:
        return result
    db.execute("""UPDATE attempts SET status='EXPIRED',outcome='VERIFICATION_FAILED',review_required=1
        WHERE user_id=? AND session_id=? AND status='OPEN' AND deadline<=?""", (user_id, session_id, stamp))
    db.execute('''INSERT INTO attendance(user_id,session_id,state,timing,locked,updated_at) VALUES(?,?,?,?,?,?)
        ON CONFLICT(user_id,session_id) DO UPDATE SET state=excluded.state,timing=excluded.timing,
        locked=excluded.locked,updated_at=excluded.updated_at''',
        (user_id, session_id, result['state'], result['timing'], int(result['confirmed']), stamp))
    return result


def location_outcome(data, boundary):
    if not isinstance(data, dict):
        return 'UNAVAILABLE'
    if boundary['shape'] == 'polygon' and boundary['polygon_json']:
        decision = evaluate_polygon_geofence(
            latitude=data.get('latitude'),
            longitude=data.get('longitude'),
            accuracy_m=data.get('accuracy_m'),
            polygon=json.loads(boundary['polygon_json']),
            max_accuracy_m=boundary['accuracy_limit_m'],
            strict_types=True,
        )
        return decision.result
    decision = evaluate_geofence(
        latitude=data.get('latitude'),
        longitude=data.get('longitude'),
        accuracy_m=data.get('accuracy_m'),
        center_lat=boundary['latitude'],
        center_lon=boundary['longitude'],
        radius_m=boundary['radius_m'],
        max_accuracy_m=boundary['accuracy_limit_m'],
        strict_types=True,
    )
    return decision.result


def resolve_session_boundary(db, session):
    zone = session['boundary_zone']
    if not zone and session['offering_id']:
        row = db.execute('SELECT boundary_zone FROM course_offerings WHERE id=?', (session['offering_id'],)).fetchone()
        if row:
            zone = row['boundary_zone']
    zone = zone or 'campus'
    boundary = db.execute(dialect_sql(
        'SELECT * FROM boundaries WHERE zone_key=? AND active=1 ORDER BY created_at DESC,rowid DESC LIMIT 1',
        'SELECT * FROM boundaries WHERE zone_key=? AND active=1 ORDER BY created_at DESC,sequence DESC LIMIT 1'),
        (zone,)).fetchone()
    if boundary is None and zone == 'campus':
        boundary = db.execute(dialect_sql(
            'SELECT * FROM boundaries WHERE active=1 ORDER BY created_at DESC,rowid DESC LIMIT 1',
            'SELECT * FROM boundaries WHERE active=1 ORDER BY created_at DESC,sequence DESC LIMIT 1')).fetchone()
    return boundary


@attendance_api.get('/windows/<window_id>/qr')
@require_user('professor', 'admin')
def qr(window_id):
    limited('qr', f'{g.user["id"]}:{window_id}', current_app.config['QR_RATE_LIMIT'])
    with transaction() as db:
        window = db.execute('SELECT * FROM windows WHERE id=?', (window_id,)).fetchone()
        if window is None:
            raise ApiError('Checkpoint not found.', 404, 'NOT_FOUND')
        # Shared session lock prevents racing with window close/archive without blocking concurrent student scans.
        session = session_access(window['session_id'], manage=True, lock_mode='shared')
        session_course_open(session)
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
        db.execute('INSERT INTO qr_tokens(hash,window_id,issued_at,expires_at) VALUES(?,?,?,?)',
                   (digest(token), window_id, stamp, expires_at))
    payload = 'SAT3:' + token
    image = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage, border=4)
    stream = io.BytesIO()
    image.save(stream)
    return jsonify({'payload': payload, 'svg': stream.getvalue().decode(),
                    'expires_at': expires_at, 'closes_at': window['closes_at'], 'server_time': stamp})


def _stage_already_verified(db, user_id, session_id, stage):
    return (
        db.execute(
            'SELECT 1 FROM checkpoints WHERE user_id=? AND session_id=? AND stage=? LIMIT 1',
            (user_id, session_id, stage),
        ).fetchone() is not None
        or db.execute(
            'SELECT 1 FROM in_person_verifications WHERE user_id=? AND session_id=? AND stage=? LIMIT 1',
            (user_id, session_id, stage),
        ).fetchone() is not None
    )


@attendance_api.post('/attempts')
@require_user('student')
def redeem():
    limited('redeem', g.user['id'], current_app.config['REDEEM_RATE_LIMIT'])
    data = body()
    token = text(data, 'qr', 200)
    expected_session = data.get('expected_session_id')
    if expected_session is not None and (not isinstance(expected_session, str) or not expected_session.strip() or len(expected_session) > 120):
        raise ApiError('Invalid expected_session_id.')
    expected_session = expected_session.strip() if isinstance(expected_session, str) else None
    if token.startswith('SAT3:'):
        token = token[5:]
    with transaction() as db:
        token_row = db.execute('SELECT * FROM qr_tokens WHERE hash=?', (digest(token),)).fetchone()
        if token_row is None:
            raise ApiError('QR is invalid. Scan the current display.', 400, 'INVALID_QR')
        window = db.execute('SELECT * FROM windows WHERE id=?', (token_row['window_id'],)).fetchone()
        if expected_session is not None and window['session_id'] != expected_session:
            raise ApiError('This QR belongs to a different class session. Open that course session to verify attendance there.', 409, 'WRONG_SESSION')
        session = session_access(window['session_id'])
        session_course_open(session)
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
        if _stage_already_verified(db, g.user['id'], window['session_id'], window['stage']):
            raise ApiError(f"{window['stage']} checkpoint is already verified for this session.", 409, 'ALREADY_VERIFIED')
        boundary = resolve_session_boundary(db, session)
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
            identifier, accepted_at, deadline = uid(), stamp, stamp + 60
            db.execute('''INSERT INTO attempts(id,user_id,session_id,window_id,stage,login_hash,boundary_id,
                accepted_at,deadline,challenge) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                (identifier, g.user['id'], window['session_id'], window['id'], window['stage'],
                 g.user['login_hash'], boundary['id'], stamp, deadline, options.challenge))
    return jsonify({'attempt_id': identifier, 'session_id': window['session_id'], 'stage': window['stage'],
                    'accepted_at': accepted_at, 'deadline': deadline, 'server_time': stamp,
                    'session_title': session['title'], 'offering_id': session['offering_id'],
                    'options': json.loads(options_to_json(options))})


def owned_attempt(db, attempt_id, stamp=None):
    stamp = now() if stamp is None else stamp
    if db.execute('''SELECT 1 FROM login_sessions s JOIN users u ON u.id=s.user_id
        WHERE s.hash=? AND u.id=? AND u.active=1 AND s.expires_at>?
          AND (s.credential_id IS NULL OR EXISTS(
              SELECT 1 FROM credentials c WHERE c.id=s.credential_id AND c.user_id=u.id AND c.revoked=0))''',
        (g.user['login_hash'], g.user['id'], stamp)).fetchone() is None:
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
        stamp = now()
        attempt = owned_attempt(db, attempt_id, stamp=stamp)
        status = attempt['status']
        if status == 'OPEN' and stamp >= attempt['deadline']:
            status = 'EXPIRED'
        return jsonify({'status': status, 'outcome': attempt['outcome'], 'deadline': attempt['deadline'],
                        'attendance': derive(db, g.user['id'], attempt['session_id'], stamp=stamp)})


@attendance_api.post('/attempts/<attempt_id>/complete')
@require_user('student')
def complete(attempt_id):
    limited('complete', g.user['id'], current_app.config['REDEEM_RATE_LIMIT'])
    data = body()
    with transaction() as db:
        pre_stamp = now()
        attempt = owned_attempt(db, attempt_id, stamp=pre_stamp)
        if attempt['status'] == 'SUCCEEDED':
            return jsonify({'ok': True, 'duplicate': True, 'attendance': derive(db, g.user['id'], attempt['session_id'], stamp=pre_stamp)})
        if attempt['status'] != 'OPEN':
            raise ApiError('Attempt is closed. Rescan an open checkpoint or request review.', 409, 'ATTEMPT_CLOSED')
        if _stage_already_verified(db, g.user['id'], attempt['session_id'], attempt['stage']):
            db.execute(
                "UPDATE attempts SET status='CANCELLED',outcome='ALREADY_VERIFIED',review_required=0,completed_at=? WHERE id=?",
                (pre_stamp, attempt_id),
            )
            raise ApiError(f"{attempt['stage']} checkpoint is already verified for this session.", 409, 'ALREADY_VERIFIED')
        window = db.execute('SELECT * FROM windows WHERE id=?', (attempt['window_id'],)).fetchone()
        session = db.execute('SELECT * FROM class_sessions WHERE id=?', (attempt['session_id'],)).fetchone()
        timing = AcceptedAttemptTiming(instant(attempt['accepted_at']))
        reason = timing.check_completion(instant(pre_stamp), cancelled=bool(window['cancelled'] or session['cancelled']))
        if reason != TimingReason.ACCEPTABLE or pre_stamp >= attempt['deadline']:
            status = 'CANCELLED' if reason == TimingReason.CANCELLED else 'EXPIRED'
            db.execute("UPDATE attempts SET status=?,outcome='VERIFICATION_FAILED',review_required=1 WHERE id=?",
                       (status, attempt_id))
            return jsonify({'state': 'VERIFICATION_FAILED', 'message': 'Attempt expired or cancelled. No absence was created.',
                            'attendance': derive(db, g.user['id'], attempt['session_id'], stamp=pre_stamp)}), 422
        verify_assertion(db, data.get('credential'), bytes(attempt['challenge']), g.user['id'], stamp=pre_stamp)
        boundary = db.execute('SELECT * FROM boundaries WHERE id=?', (attempt['boundary_id'],)).fetchone()
        result = location_outcome(data.get('location'), boundary)
        stamp = now()
        if db.execute('''SELECT 1 FROM login_sessions s JOIN users u ON u.id=s.user_id
            WHERE s.hash=? AND u.id=? AND u.active=1 AND s.expires_at>?
              AND (s.credential_id IS NULL OR EXISTS(
                  SELECT 1 FROM credentials c WHERE c.id=s.credential_id AND c.user_id=u.id AND c.revoked=0))''',
            (g.user['login_hash'], g.user['id'], stamp)).fetchone() is None:
            raise ApiError('Login session expired before completion.', 401, 'AUTH_REQUIRED')
        if timing.check_completion(instant(stamp)) != TimingReason.ACCEPTABLE or stamp >= attempt['deadline']:
            # Roll back credential counter as well: verification did not commit in time.
            raise ApiError('Verification did not finish within 60 seconds. Rescan or request review.', 422, 'VERIFICATION_FAILED')
        if result != 'INSIDE':
            outcome = {'UNAVAILABLE': 'VERIFICATION_FAILED', 'UNCERTAIN': 'PENDING_REVIEW', 'OUTSIDE': 'OUTSIDE_GEOFENCE'}[result]
            db.execute('''UPDATE attempts SET status='FAILED',outcome=?,geofence_result=?,review_required=?,completed_at=?
                WHERE id=?''', (outcome, result, int(result != 'OUTSIDE'), stamp, attempt_id))
            return jsonify({'state': outcome, 'message': 'Location was not confirmed. No absence was created; rescan or request review.',
                            'attendance': derive(db, g.user['id'], attempt['session_id'], stamp=stamp)}), (202 if result == 'UNCERTAIN' else 422)
        inserted = db.execute('''INSERT INTO checkpoints(user_id,session_id,stage,attempt_id,accepted_at,completed_at,geofence_result)
            VALUES(?,?,?,?,?,?,'INSIDE') ON CONFLICT(user_id,session_id,stage) DO NOTHING''',
            (g.user['id'], attempt['session_id'], attempt['stage'], attempt_id, attempt['accepted_at'], stamp))
        db.execute("UPDATE attempts SET status='SUCCEEDED',outcome='VERIFIED',geofence_result='INSIDE',completed_at=? WHERE id=?",
                   (stamp, attempt_id))
        if inserted.rowcount:
            audit(db, g.user['id'], CHECKPOINT_VERIFIED, attempt['session_id'], {'stage': attempt['stage']}, stamp=stamp)
        attendance_result = derive(db, g.user['id'], attempt['session_id'], stamp=stamp)
    return jsonify({'ok': True, 'attendance': attendance_result})


@attendance_api.post('/attempts/<attempt_id>/failure')
@require_user('student')
def report_failure(attempt_id):
    """Record a failed attempt for review without granting attendance."""
    limited('failure', g.user['id'], current_app.config['REDEEM_RATE_LIMIT'])
    body()
    with transaction() as db:
        stamp = now()
        attempt = owned_attempt(db, attempt_id, stamp=stamp)
        if attempt['status'] == 'OPEN':
            db.execute("UPDATE attempts SET status='FAILED',outcome='VERIFICATION_FAILED',review_required=1 WHERE id=?", (attempt_id,))
        return jsonify({'attendance': derive(db, g.user['id'], attempt['session_id'], stamp=stamp)})


@attendance_api.post('/sessions/<session_id>/in-person')
@require_user('professor', 'admin')
def verify_in_person(session_id):
    """Audited in-class fallback for accessibility or unavailable-device situations."""
    data = body()
    student_id = text(data, 'student_id')
    stage = text(data, 'stage', 10)
    reason = text(data, 'reason', 40)
    raw_note = data.get('note', '')
    if raw_note is None:
        raw_note = ''
    if not isinstance(raw_note, str) or len(raw_note.strip()) > 300:
        raise ApiError('Note must be at most 300 characters.')
    note = raw_note.strip()
    if stage not in ('START', 'END', 'BOTH'):
        raise ApiError('Choose START, END or BOTH.')
    if reason not in ('ACCESSIBILITY', 'DEVICE_UNAVAILABLE', 'TECHNICAL_FAILURE'):
        raise ApiError('Choose ACCESSIBILITY, DEVICE_UNAVAILABLE or TECHNICAL_FAILURE.')
    stages = ['START', 'END'] if stage == 'BOTH' else [stage]
    with transaction(extra_users=[student_id]) as db:
        session = session_access(session_id, manage=True)
        session_course_open(session)
        if session['cancelled'] or session['archived_at'] is not None:
            raise ApiError('Cannot record in-person verification on a cancelled or archived session.', 409, 'SESSION_UNAVAILABLE')
        if db.execute('SELECT 1 FROM enrolments WHERE user_id=? AND session_id=?', (student_id, session_id)).fetchone() is None:
            raise ApiError('Student is not enrolled in this session.', 404)
        stamp = now()
        for item in stages:
            db.execute('''INSERT INTO in_person_verifications(user_id,session_id,stage,reason,verified_by,created_at)
                VALUES(?,?,?,?,?,?) ON CONFLICT(user_id,session_id,stage)
                DO UPDATE SET reason=excluded.reason,verified_by=excluded.verified_by,created_at=excluded.created_at''',
                (student_id, session_id, item, reason, g.user['id'], stamp))
        audit(db, g.user['id'], IN_PERSON_VERIFIED, session_id,
              {'student_id': student_id, 'stages': stages, 'reason': reason, 'note': note}, stamp=stamp)
        result = derive(db, student_id, session_id, stamp=stamp)
    return jsonify({'ok': True, 'attendance': result})
