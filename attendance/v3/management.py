from flask import Blueprint, g, jsonify, request

from .attendance import assess_attendance, derive
from .auth import create_user, invite_user
from .common import ApiError, audit, body, now, number, require_user, session_access, text, uid, page_request, page_info
from .db import get_db, read_snapshot, transaction, dialect_sql, lock_resource

management = Blueprint('v3_management', __name__, url_prefix='/api/v3')


@management.get('/users')
@require_user('admin')
def users():
    limit, offset, query, pattern = page_request()
    role = request.args.get('role', 'all'); active = request.args.get('active', 'all')
    if role not in ('all', 'admin', 'professor', 'student') or active not in ('all', 'active', 'inactive'):
        raise ApiError('Invalid account filter.')
    clauses = []; values = []
    if role != 'all': clauses.append('role=?'); values.append(role)
    if active != 'all': clauses.append('active=?'); values.append(int(active == 'active'))
    if query:
        clauses.append("(LOWER(name) LIKE ? ESCAPE '\\' OR LOWER(reference) LIKE ? ESCAPE '\\')")
        values.extend((pattern, pattern))
    where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    rows = get_db().execute('SELECT id,reference,name,role,active FROM users' + where + ' ORDER BY name,id LIMIT ? OFFSET ?',
                            (*values, limit+1, offset)).fetchall()
    return jsonify({'users': [dict(r) for r in rows[:limit]], 'page': page_info(rows, limit, offset)})


@management.post('/users/<user_id>/status')
@require_user('admin')
def student_status(user_id):
    data = body()
    active = data.get('active')
    if type(active) is not bool:
        raise ApiError('active must be a boolean.')
    reason = text(data, 'reason', 300)
    with transaction() as db:
        lock_resource(db, 'user', user_id)
        user = db.execute("SELECT * FROM users WHERE id=? AND role='student'", (user_id,)).fetchone()
        if user is None:
            raise ApiError('Student account not found. Staff status cannot be changed here.', 404)
        if bool(user['active']) == active:
            return jsonify({'ok': True, 'active': active, 'unchanged': True})
        stamp = now()
        db.execute('UPDATE users SET active=? WHERE id=?', (int(active), user_id))
        if not active:
            db.execute('UPDATE login_sessions SET expires_at=CASE WHEN expires_at<? THEN expires_at ELSE ? END WHERE user_id=?', (stamp, stamp, user_id))
            db.execute('UPDATE invitations SET used_at=? WHERE user_id=? AND used_at IS NULL', (stamp, user_id))
            db.execute('UPDATE auth_challenges SET used=1 WHERE user_id=?', (user_id,))
            db.execute("UPDATE attempts SET status='CANCELLED',outcome='VERIFICATION_FAILED',review_required=1 WHERE user_id=? AND status='OPEN'", (user_id,))
        audit(db, g.user['id'], 'STUDENT_REACTIVATED' if active else 'STUDENT_DEACTIVATED', user_id,
              {'reason': reason, 'previous_active': bool(user['active']), 'active': active})
    return jsonify({'ok': True, 'active': active})


@management.post('/users')
@require_user('admin')
def add_user():
    data = body()
    with transaction() as db:
        identifier, invitation = create_user(db, text(data, 'reference'), text(data, 'name'), text(data, 'role'), g.user['id'])
    return jsonify({'id': identifier, 'invitation': invitation, 'expires_in': 900}), 201


@management.post('/users/<user_id>/recover')
@require_user('admin')
def recover(user_id):
    data = body()
    if data.get('identity_checked') is not True:
        raise ApiError('An authorised identity recheck is required.')
    reason = text(data, 'reason', 300)
    with transaction() as db:
        lock_resource(db, 'user', user_id)
        if db.execute('SELECT 1 FROM users WHERE id=? AND active=1', (user_id,)).fetchone() is None:
            raise ApiError('Active user not found.', 404)
        db.execute('UPDATE credentials SET revoked=1 WHERE user_id=?', (user_id,))
        db.execute('UPDATE login_sessions SET expires_at=? WHERE user_id=?', (now(), user_id))
        db.execute("UPDATE attempts SET status='CANCELLED',outcome='VERIFICATION_FAILED',review_required=1 WHERE user_id=? AND status='OPEN'", (user_id,))
        token = invite_user(db, user_id, g.user['id'])
        audit(db, g.user['id'], 'CREDENTIAL_RECOVERY', user_id, {'reason': reason})
    return jsonify({'invitation': token, 'expires_in': 900})


@management.get('/boundary')
@require_user('admin')
def boundary():
    row = get_db().execute(dialect_sql('SELECT * FROM boundaries ORDER BY created_at DESC,rowid DESC LIMIT 1',
                                      'SELECT * FROM boundaries ORDER BY created_at DESC,sequence DESC LIMIT 1')).fetchone()
    return jsonify({'boundary': dict(row) if row else None})


@management.post('/boundary')
@require_user('admin')
def set_boundary():
    data = body()
    values = (text(data, 'label'), number(data, 'latitude', -90, 90), number(data, 'longitude', -180, 180),
              number(data, 'radius_m', 1, 100000), number(data, 'accuracy_limit_m', 1, 10000))
    identifier = uid()
    with transaction() as db:
        lock_resource(db, 'configuration', 'boundary')
        db.execute('INSERT INTO boundaries(id,label,latitude,longitude,radius_m,accuracy_limit_m,created_by,created_at) VALUES(?,?,?,?,?,?,?,?)', (identifier, *values, g.user['id'], now()))
        audit(db, g.user['id'], 'BOUNDARY_VERSION_CREATED', identifier)
    return jsonify({'id': identifier, 'message': 'Boundary saved. Previously accepted attempts retain their boundary version.'}), 201


@management.get('/sessions')
@management.get('/sessions/<session_id>')
@require_user()
def sessions(session_id=None):
    limit, offset, query, pattern = page_request()
    scope = request.args.get('scope', 'all' if session_id else 'active')
    if scope not in ('active', 'archived', 'all'):
        raise ApiError('Choose active, archived or all sessions.')
    changed = []
    clauses, parameters = [], []
    if session_id:
        session_access(session_id)
        clauses.append('s.id=?'); parameters.append(session_id)
        limit, offset = 1, 0
    if query:
        clauses.append("LOWER(s.title) LIKE ? ESCAPE '\\'"); parameters.append(pattern)
    if scope != 'all':
        clauses.append('s.archived_at IS NULL' if scope == 'active' else 's.archived_at IS NOT NULL')
    if g.user['role'] == 'professor':
        clauses.append('s.professor_id=?'); parameters.append(g.user['id'])
    elif g.user['role'] == 'student':
        clauses.append('EXISTS(SELECT 1 FROM enrolments e WHERE e.session_id=s.id AND e.user_id=?)')
        parameters.append(g.user['id'])
    where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    with read_snapshot() as db:
        rows = db.execute('SELECT s.* FROM class_sessions s' + where + ' ORDER BY s.created_at DESC,s.id LIMIT ? OFFSET ?',
                          (*parameters, limit+1, offset)).fetchall()
        page = page_info(rows, limit, offset)
        result = []
        for row in rows[:limit]:
            item = dict(row)
            windows = db.execute(dialect_sql('''SELECT * FROM (
                SELECT *, ROW_NUMBER() OVER(PARTITION BY stage ORDER BY created_at DESC,rowid DESC) AS position
                FROM windows WHERE session_id=?) AS ranked WHERE position=1''', '''SELECT * FROM (
                SELECT *, ROW_NUMBER() OVER(PARTITION BY stage ORDER BY created_at DESC,sequence DESC) AS position
                FROM windows WHERE session_id=?) AS ranked WHERE position=1'''), (row['id'],)).fetchall()
            latest = {}
            for window in windows:
                if window['stage'] not in latest:
                    w = dict(window)
                    w.pop('position', None)
                    w['open'] = not (window['cancelled'] or row['cancelled']) and window['closed_at'] is None and window['opens_at'] <= now() < window['closes_at']
                    latest[window['stage']] = w
            item['windows'] = list(latest.values())
            if g.user['role'] == 'student':
                item['attendance'], dirty = assess_attendance(db, g.user['id'], row['id'])
                if dirty:
                    changed.append(item)
            result.append(item)
    if changed:
        with transaction() as db:
            for item in changed:
                session_access(item['id'])
                item['attendance'] = derive(db, g.user['id'], item['id'])
    return jsonify({'sessions': result, 'page': page, 'server_time': now()})


@management.post('/sessions')
@require_user('professor', 'admin')
def add_session():
    data = body()
    professor = g.user['id'] if g.user['role'] == 'professor' else text(data, 'professor_id')
    identifier = uid()
    with transaction() as db:
        lock_resource(db, 'user', professor)
        if db.execute("SELECT 1 FROM users WHERE id=? AND role='professor' AND active=1", (professor,)).fetchone() is None:
            raise ApiError('Assign an active professor.')
        db.execute('INSERT INTO class_sessions(id,title,professor_id,cancelled,created_at) VALUES(?,?,?,0,?)', (identifier, text(data, 'title'), professor, now()))
        audit(db, g.user['id'], 'SESSION_CREATED', identifier)
    return jsonify({'id': identifier}), 201


@management.post('/sessions/<session_id>/enrol')
@require_user('professor', 'admin')
def enrol(session_id):
    reference = text(body(), 'reference')
    with transaction() as db:
        student = db.execute("SELECT id FROM users WHERE reference=? AND role='student' AND active=1", (reference,)).fetchone()
        if student is None:
            raise ApiError('Active student reference not found.', 404)
        lock_resource(db, 'user', student['id'])
        if db.execute('SELECT 1 FROM users WHERE id=? AND active=1', (student['id'],)).fetchone() is None:
            raise ApiError('Active student reference not found.', 404)
        session = session_access(session_id, manage=True)
        if session['archived_at'] is not None:
            raise ApiError('Restore the archived session before adding enrolments.', 409, 'SESSION_ARCHIVED')
        db.execute('INSERT INTO enrolments VALUES(?,?) ON CONFLICT(session_id,user_id) DO NOTHING', (session_id, student['id']))
        audit(db, g.user['id'], 'STUDENT_ENROLLED', session_id, {'student_id': student['id']})
    return jsonify({'ok': True})


@management.post('/sessions/<session_id>/windows')
@require_user('professor', 'admin')
def open_window(session_id):
    data = body()
    stage = text(data, 'stage')
    if stage not in ('START', 'END'):
        raise ApiError('Choose START or END.')
    duration = number(data, 'duration_seconds', 1, 86400)
    opens_at = number(data, 'opens_at') if 'opens_at' in data else now()
    if opens_at < now()-1:
        raise ApiError('Cannot backdate a checkpoint window.')
    identifier = uid()
    with transaction() as db:
        session = session_access(session_id, manage=True)
        if session['cancelled'] or session['archived_at'] is not None:
            raise ApiError('Session is cancelled or archived. Restore an archived session first.', 409, 'SESSION_UNAVAILABLE')
        opens_at = number(data, 'opens_at') if 'opens_at' in data else now()
        if opens_at < now()-1:
            raise ApiError('Cannot backdate a checkpoint window.')
        db.execute('UPDATE windows SET closed_at=? WHERE session_id=? AND stage=? AND closed_at IS NULL',
                   (now(), session_id, stage))
        db.execute('INSERT INTO windows(id,session_id,stage,opens_at,closes_at,closed_at,cancelled,created_at) VALUES(?,?,?,?,?,NULL,0,?)',
                   (identifier, session_id, stage, opens_at, opens_at+duration, now()))
        audit(db, g.user['id'], 'WINDOW_OPENED', identifier, {'stage': stage, 'opens_at': opens_at, 'duration_seconds': duration})
    return jsonify({'id': identifier}), 201


@management.post('/sessions/<session_id>/archive')
@require_user('professor', 'admin')
def archive_session(session_id):
    archived = body().get('archived')
    if type(archived) is not bool:
        raise ApiError('archived must be a boolean.')
    with transaction() as db:
        session = session_access(session_id, manage=True)
        if (session['archived_at'] is not None) == archived:
            return jsonify({'ok': True, 'unchanged': True})
        stamp = now()
        if archived:
            window = db.execute('''SELECT 1 FROM windows WHERE session_id=? AND cancelled=0
                AND closed_at IS NULL AND closes_at>?''', (session_id, stamp)).fetchone()
            attempt = db.execute("SELECT 1 FROM attempts WHERE session_id=? AND status='OPEN' AND deadline>?", (session_id, stamp)).fetchone()
            if window or attempt:
                raise ApiError('Close scheduled/open checkpoints and wait for accepted attempts to finish before archiving.', 409, 'SESSION_BUSY')
            # Freeze old windows as closed so restoring cannot revive one even
            # if the system clock moves backwards. No accepted deadline changes.
            db.execute('UPDATE windows SET closed_at=COALESCE(closed_at,?) WHERE session_id=?', (stamp, session_id))
        db.execute('UPDATE class_sessions SET archived_at=? WHERE id=?', (stamp if archived else None, session_id))
        audit(db, g.user['id'], 'SESSION_ARCHIVED' if archived else 'SESSION_RESTORED', session_id)
    return jsonify({'ok': True, 'archived': archived})


@management.post('/windows/<window_id>/close')
@require_user('professor', 'admin')
def close_window(window_id):
    data = body()
    if type(data.get('cancel', False)) is not bool:
        raise ApiError('cancel must be a boolean.')
    with transaction() as db:
        window = db.execute('SELECT * FROM windows WHERE id=?', (window_id,)).fetchone()
        if window is None:
            raise ApiError('Checkpoint not found.', 404)
        session_access(window['session_id'], manage=True)
        cancel = data.get('cancel', False)
        db.execute('UPDATE windows SET closed_at=COALESCE(closed_at,?),cancelled=CASE WHEN cancelled=1 THEN 1 ELSE ? END WHERE id=?',
                   (now(), int(cancel), window_id))
        if cancel:
            db.execute("UPDATE attempts SET status='CANCELLED',outcome='VERIFICATION_FAILED',review_required=1 WHERE window_id=? AND status='OPEN'", (window_id,))
        audit(db, g.user['id'], 'WINDOW_CANCELLED' if cancel else 'WINDOW_CLOSED', window_id)
    return jsonify({'ok': True})


@management.get('/sessions/<session_id>/attendance')
@require_user('professor', 'admin')
def roster(session_id):
    limit, offset, query, pattern = page_request(100)
    session_access(session_id, manage=True)
    changed = []
    with read_snapshot() as db:
        students = db.execute('''SELECT u.id,u.reference,u.name,r.reason AS review_reason FROM users u JOIN enrolments e ON e.user_id=u.id
            LEFT JOIN review_requests r ON r.user_id=u.id AND r.session_id=e.session_id AND r.open=1
            WHERE e.session_id=? AND (LOWER(u.name) LIKE ? ESCAPE '\\' OR LOWER(u.reference) LIKE ? ESCAPE '\\')
            ORDER BY u.name,u.id LIMIT ? OFFSET ?''', (session_id, pattern, pattern, limit+1, offset)).fetchall()
        page = page_info(students, limit, offset)
        rows = []
        for student in students[:limit]:
            result, dirty = assess_attendance(db, student['id'], session_id)
            row = {**dict(student), **result}
            rows.append(row)
            if dirty:
                changed.append(row)
    if changed:
        with transaction() as db:
            for row in sorted(changed, key=lambda item: item['id']):
                lock_resource(db, 'user', row['id'])
            session_access(session_id, manage=True)
            for row in changed:
                row.update(derive(db, row['id'], session_id))
    return jsonify({'attendance': rows, 'page': page})


@management.post('/sessions/<session_id>/review-request')
@require_user('student')
def request_review(session_id):
    session_access(session_id)
    reason = body().get('reason')
    if reason not in ('TECHNICAL_ISSUE', 'DISPUTED_RESULT', 'OTHER'):
        raise ApiError('Choose a review reason.')
    with transaction() as db:
        db.execute('''INSERT INTO review_requests VALUES(?,?,?,1,?) ON CONFLICT(user_id,session_id)
            DO UPDATE SET reason=excluded.reason,open=1,created_at=excluded.created_at''',
            (g.user['id'], session_id, reason, now()))
        audit(db, g.user['id'], 'REVIEW_REQUESTED', session_id, {'reason': reason})
        result = derive(db, g.user['id'], session_id)
    return jsonify({'attendance': result, 'message': 'Review requested. Confirmed records remain protected.'})


@management.get('/sessions/<session_id>/reviews')
@require_user('professor', 'admin')
def reviews(session_id):
    session_access(session_id, manage=True)
    limit, offset, _, pattern = page_request(100)
    # Compatibility endpoint; roster pages include their own matching review reason.
    rows = get_db().execute('''SELECT r.user_id,u.reference,u.name,r.reason,r.created_at FROM review_requests r
        JOIN users u ON u.id=r.user_id WHERE r.session_id=? AND r.open=1
        AND (LOWER(u.name) LIKE ? ESCAPE '\\' OR LOWER(u.reference) LIKE ? ESCAPE '\\')
        ORDER BY u.name,u.id LIMIT ? OFFSET ?''', (session_id, pattern, pattern, limit+1, offset)).fetchall()
    return jsonify({'reviews': [dict(row) for row in rows[:limit]], 'page': page_info(rows, limit, offset)})


@management.post('/sessions/<session_id>/review')
@require_user('professor', 'admin')
def resolve_review(session_id):
    session_access(session_id, manage=True)
    data = body()
    student = text(data, 'student_id')
    state, timing = data.get('state'), data.get('timing')
    if state not in ('PRESENT', 'ABSENT', 'PENDING_REVIEW') or timing not in (None, 'ON_TIME', 'LATE'):
        raise ApiError('Invalid reviewed result.')
    if state != 'PRESENT' and timing is not None:
        raise ApiError('Timing flag requires PRESENT.')
    reason = text(data, 'reason', 300)
    with transaction() as db:
        lock_resource(db, 'user', student)
        session_access(session_id, manage=True)
        if db.execute('SELECT 1 FROM enrolments WHERE user_id=? AND session_id=?', (student, session_id)).fetchone() is None:
            raise ApiError('Student is not enrolled.', 404)
        previous = derive(db, student, session_id)
        db.execute('''INSERT INTO attendance VALUES(?,?,?,?,1,?) ON CONFLICT(user_id,session_id)
            DO UPDATE SET state=excluded.state,timing=excluded.timing,locked=1,updated_at=excluded.updated_at''',
            (student, session_id, state, timing, now()))
        db.execute('UPDATE review_requests SET open=0 WHERE user_id=? AND session_id=?', (student, session_id))
        audit(db, g.user['id'], 'ATTENDANCE_REVIEWED', session_id,
              {'student_id': student, 'reason': reason, 'previous': previous, 'new': {'state': state, 'timing': timing}})
    return jsonify({'ok': True})


@management.get('/audit')
@require_user('admin')
def audit_log():
    return jsonify({'audit': [dict(row) for row in get_db().execute('SELECT * FROM audit ORDER BY id DESC LIMIT 100')]})
