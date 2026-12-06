from collections import defaultdict
import json
from flask import Blueprint, current_app, g, jsonify, request

from attendance.geo import validate_polygon
from .attendance import assess_attendance_batch, derive
from .audit_events import (
    ACTION_TO_CATEGORY,
    ATTENDANCE_REVIEWED,
    AUDIT_CATEGORIES,
    BOUNDARY_VERSION_CREATED,
    CREDENTIAL_RECOVERY,
    REVIEW_REQUESTED,
    SESSION_ARCHIVED,
    SESSION_CANCELLED,
    SESSION_CREATED,
    SESSION_RESTORED,
    SESSION_ROSTER_SYNCED,
    SESSION_UPDATED,
    STUDENT_DEACTIVATED,
    STUDENT_ENROLLED,
    STUDENT_REACTIVATED,
    USER_DEACTIVATED,
    USER_PROGRAMME_UPDATED,
    USER_REACTIVATED,
    USER_UPDATED,
    WINDOW_CANCELLED,
    WINDOW_CLOSED,
    WINDOW_OPENED,
)
from .auth import create_user, invite_user
from .academics import offering_access, session_course_open, structure_lock, iso_date, valid_zone_key, valid_programme_level
from .common import ApiError, audit, body, limited, now, number, require_user, session_access, text, uid, page_request, page_info
from .db import get_db, read_snapshot, transaction, dialect_sql, lock_resource

management = Blueprint('v3_management', __name__, url_prefix='/api/v3')


def _boundary_json(row):
    item = dict(row)
    item['polygon'] = json.loads(item['polygon_json']) if item.get('polygon_json') else None
    item.pop('polygon_json', None)
    return item


@management.get('/users')
@require_user('admin')
def users():
    limit, offset, query, pattern = page_request()
    role = request.args.get('role', 'all'); active = request.args.get('active', 'all')
    if role not in ('all', 'admin', 'professor', 'student') or active not in ('all', 'active', 'inactive'):
        raise ApiError('Invalid account filter.')
    clauses = []; values = []
    if role != 'all': clauses.append('u.role=?'); values.append(role)
    if active != 'all': clauses.append('u.active=?'); values.append(int(active == 'active'))
    raw_level = request.args.get('level')
    if raw_level:
        clauses.append('p.level=?')
        values.append(valid_programme_level(raw_level))
    prog_id = request.args.get('programme_id')
    if prog_id == 'unassigned':
        clauses.append('u.programme_id IS NULL')
    elif prog_id:
        clauses.append('u.programme_id=?')
        values.append(prog_id)
    semester_id = request.args.get('semester_id')
    if semester_id:
        clauses.append('EXISTS(SELECT 1 FROM course_enrolments ce JOIN course_offerings o ON o.id=ce.offering_id WHERE ce.user_id=u.id AND ce.active=1 AND o.semester_id=?)')
        values.append(semester_id)
    course_id = request.args.get('course_id')
    if course_id:
        clauses.append('EXISTS(SELECT 1 FROM course_enrolments ce JOIN course_offerings o ON o.id=ce.offering_id WHERE ce.user_id=u.id AND ce.active=1 AND o.course_id=?)')
        values.append(course_id)
    offering_id = request.args.get('offering_id')
    if offering_id:
        clauses.append('EXISTS(SELECT 1 FROM course_enrolments ce WHERE ce.user_id=u.id AND ce.active=1 AND ce.offering_id=?)')
        values.append(offering_id)
    if query:
        clauses.append("(LOWER(u.name) LIKE ? ESCAPE '\\' OR LOWER(u.reference) LIKE ? ESCAPE '\\')")
        values.extend((pattern, pattern))
    where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    with read_snapshot() as db:
        rows = db.execute(
            '''SELECT u.id,u.reference,u.name,u.role,u.active,u.programme_id,
                      p.code AS programme_code,p.name AS programme_name,p.level AS programme_level
               FROM users u LEFT JOIN programmes p ON p.id=u.programme_id''' + where +
            ' ORDER BY u.name,u.id LIMIT ? OFFSET ?',
            (*values, limit + 1, offset),
        ).fetchall()
        selected = rows[:limit]
        enrol_map = defaultdict(list)
        student_ids = [r['id'] for r in selected if r['role'] == 'student']
        if student_ids:
            ph = ','.join('?' for _ in student_ids)
            for er in db.execute(
                f'''SELECT ce.user_id, o.id AS offering_id, c.code, o.section, t.label AS semester_label, ce.cross_programme
                    FROM course_enrolments ce JOIN course_offerings o ON o.id=ce.offering_id
                    JOIN courses c ON c.id=o.course_id JOIN semesters t ON t.id=o.semester_id
                    WHERE ce.active=1 AND ce.user_id IN ({ph})
                    ORDER BY t.starts_on DESC, c.code, o.section''',
                student_ids,
            ):
                enrol_map[er['user_id']].append({
                    'offering_id': er['offering_id'],
                    'code': er['code'],
                    'section': er['section'],
                    'semester_label': er['semester_label'],
                    'cross_programme': bool(er['cross_programme']),
                })
    items = []
    for r in selected:
        item = dict(r)
        if item['role'] == 'student':
            item['enrolments'] = enrol_map.get(item['id'], [])
        items.append(item)
    return jsonify({'users': items, 'page': page_info(rows, limit, offset)})


@management.post('/users/<user_id>/edit')
@require_user('admin')
def edit_user(user_id):
    data = body()
    has_name = 'name' in data and data.get('name') not in (None, '')
    has_programme = 'programme_id' in data
    if not has_name and not has_programme:
        raise ApiError('Provide name or programme_id to update.')
    new_pid = None
    if has_programme:
        raw_pid = data.get('programme_id')
        if isinstance(raw_pid, str):
            new_pid = raw_pid.strip() or None
        elif raw_pid is not None:
            raise ApiError('programme_id must be text or null.')
    with transaction(extra_users=[user_id]) as db:
        old = db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        if old is None:
            raise ApiError('Account not found.', 404, 'NOT_FOUND')
        final_name = text(data, 'name') if has_name else old['name']
        final_pid = old['programme_id']
        if has_programme:
            if old['role'] != 'student' and new_pid is not None:
                raise ApiError('Only student accounts can be assigned to a programme.')
            if new_pid is not None:
                if db.execute('SELECT 1 FROM programmes WHERE id=? AND archived_at IS NULL', (new_pid,)).fetchone() is None:
                    raise ApiError('Select an active programme.')
            final_pid = new_pid
        stamp = now()
        db.execute('UPDATE users SET name=?,programme_id=? WHERE id=?', (final_name, final_pid, user_id))
        if has_name and final_name != old['name']:
            audit(db, g.user['id'], USER_UPDATED, user_id,
                  {'previous_name': old['name'], 'name': final_name}, stamp=stamp)
        if has_programme and final_pid != old['programme_id']:
            audit(db, g.user['id'], USER_PROGRAMME_UPDATED, user_id,
                  {'previous_programme_id': old['programme_id'], 'programme_id': final_pid}, stamp=stamp)
    return jsonify({'ok': True})


@management.post('/users/bulk-programme')
@require_user('admin')
def bulk_assign_programme():
    """Assign a batch of student accounts (by user_ids or references) to a Programme + Level."""
    data = body()
    raw_pid = data.get('programme_id')
    if isinstance(raw_pid, str):
        programme_id = raw_pid.strip() or None
    elif raw_pid is None:
        programme_id = None
    else:
        raise ApiError('programme_id must be text or null.')
    raw_ids = data.get('user_ids')
    raw_refs = data.get('references')
    if raw_ids is not None and (not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 500):
        raise ApiError('user_ids must be a list of 1 to 500 IDs.')
    if raw_refs is not None and (not isinstance(raw_refs, list) or not 1 <= len(raw_refs) <= 500):
        raise ApiError('references must be a list of 1 to 500 student references.')
    if raw_ids is None and raw_refs is None:
        raise ApiError('Provide user_ids or references.')
    if raw_ids is not None:
        targets = list(dict.fromkeys(v.strip() for v in raw_ids if isinstance(v, str) and v.strip()))
        key_col = 'id'
    else:
        targets = list(dict.fromkeys(v.strip() for v in raw_refs if isinstance(v, str) and v.strip()))
        key_col = 'reference'
    if not targets:
        raise ApiError('Provide at least one student.')
    ph = ','.join('?' for _ in targets)
    pre = get_db().execute(f"SELECT id FROM users WHERE role='student' AND {key_col} IN ({ph})", targets).fetchall()
    extra = [r['id'] for r in pre]
    updated = []
    with transaction(extra_users=extra) as db:
        if programme_id is not None:
            if db.execute('SELECT 1 FROM programmes WHERE id=? AND archived_at IS NULL', (programme_id,)).fetchone() is None:
                raise ApiError('Select an active programme.')
        rows = db.execute(f"SELECT id,reference,programme_id FROM users WHERE role='student' AND {key_col} IN ({ph})", targets).fetchall()
        stamp = now()
        for r in rows:
            db.execute('UPDATE users SET programme_id=? WHERE id=?', (programme_id, r['id']))
            updated.append(r['reference'])
        audit(db, g.user['id'], USER_PROGRAMME_UPDATED, 'users',
              {'programme_id': programme_id, 'updated_count': len(updated)}, stamp=stamp)
    return jsonify({'ok': True, 'updated': updated})


@management.post('/users/<user_id>/status')
@require_user('admin')
def account_status(user_id):
    data = body()
    active = data.get('active')
    if type(active) is not bool:
        raise ApiError('active must be a boolean.')
    reason = text(data, 'reason', 300)
    with transaction(extra_users=[user_id]) as db:
        user = db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        if user is None:
            raise ApiError('Account not found.', 404)
        if not active and user_id == g.user['id']:
            raise ApiError('You cannot deactivate your own active administrator account.', 409, 'SELF_DEACTIVATION_BLOCKED')
        if bool(user['active']) == active:
            return jsonify({'ok': True, 'active': active, 'unchanged': True})
        if not active and user['role'] == 'admin':
            other_admins = db.execute("SELECT count(*) FROM users WHERE role='admin' AND active=1 AND id!=?", (user_id,)).fetchone()[0]
            if other_admins < 1:
                raise ApiError('Cannot deactivate the last active administrator.', 409, 'LAST_ADMIN_PROTECTED')
        stamp = now()
        db.execute('UPDATE users SET active=? WHERE id=?', (int(active), user_id))
        if not active:
            db.execute('UPDATE login_sessions SET expires_at=CASE WHEN expires_at<? THEN expires_at ELSE ? END WHERE user_id=?', (stamp, stamp, user_id))
            db.execute('UPDATE invitations SET used_at=? WHERE user_id=? AND used_at IS NULL', (stamp, user_id))
            db.execute('UPDATE auth_challenges SET used=1 WHERE user_id=?', (user_id,))
            db.execute("UPDATE attempts SET status='CANCELLED',outcome='VERIFICATION_FAILED',review_required=1 WHERE user_id=? AND status='OPEN'", (user_id,))
        if user['role'] == 'student':
            action = STUDENT_REACTIVATED if active else STUDENT_DEACTIVATED
        else:
            action = USER_REACTIVATED if active else USER_DEACTIVATED
        audit(db, g.user['id'], action, user_id,
              {'role': user['role'], 'reason': reason, 'previous_active': bool(user['active']), 'active': active}, stamp=stamp)
    return jsonify({'ok': True, 'active': active})


@management.post('/users')
@require_user('admin')
def add_user():
    data = body()
    ttl = data.get('ttl_seconds')
    programme_id = data.get('programme_id')
    with transaction() as db:
        identifier, invitation = create_user(
            db, text(data, 'reference'), text(data, 'name'), text(data, 'role'),
            g.user['id'], ttl=ttl, programme_id=programme_id,
        )
    effective_ttl = int(ttl if ttl is not None else current_app.config.get('INVITATION_TTL_SECONDS', 900))
    return jsonify({'id': identifier, 'invitation': invitation, 'expires_in': effective_ttl}), 201


@management.post('/users/<user_id>/recover')
@require_user('admin')
def recover(user_id):
    data = body()
    if data.get('identity_checked') is not True:
        raise ApiError('An authorised identity recheck is required.')
    reason = text(data, 'reason', 300)
    ttl = data.get('ttl_seconds')
    with transaction(extra_users=[user_id]) as db:
        if db.execute('SELECT 1 FROM users WHERE id=? AND active=1', (user_id,)).fetchone() is None:
            raise ApiError('Active user not found.', 404)
        stamp = now()
        db.execute('UPDATE credentials SET revoked=1,revoked_at=COALESCE(revoked_at,?),revoked_by=COALESCE(revoked_by,?) WHERE user_id=? AND revoked=0',
                   (stamp, g.user['id'], user_id))
        db.execute('UPDATE login_sessions SET expires_at=CASE WHEN expires_at<? THEN expires_at ELSE ? END WHERE user_id=?',
                   (stamp, stamp, user_id))
        db.execute('UPDATE auth_challenges SET used=1 WHERE user_id=?', (user_id,))
        db.execute("UPDATE attempts SET status='CANCELLED',outcome='VERIFICATION_FAILED',review_required=1 WHERE user_id=? AND status='OPEN'", (user_id,))
        token = invite_user(db, user_id, g.user['id'], ttl=ttl, purpose='recovery', stamp=stamp)
        audit(db, g.user['id'], CREDENTIAL_RECOVERY, user_id, {'reason': reason}, stamp=stamp)
    effective_ttl = int(ttl if ttl is not None else current_app.config.get('INVITATION_TTL_SECONDS', 900))
    return jsonify({'invitation': token, 'expires_in': effective_ttl})


def _latest_zones(db):
    sql = dialect_sql(
        '''SELECT * FROM (SELECT *, ROW_NUMBER() OVER(PARTITION BY zone_key ORDER BY created_at DESC,rowid DESC) AS position
            FROM boundaries WHERE active=1) AS ranked WHERE position=1 ORDER BY zone_key''',
        '''SELECT * FROM (SELECT *, ROW_NUMBER() OVER(PARTITION BY zone_key ORDER BY created_at DESC,sequence DESC) AS position
            FROM boundaries WHERE active=1) AS ranked WHERE position=1 ORDER BY zone_key''')
    rows = []
    for row in db.execute(sql):
        item = _boundary_json(row)
        item.pop('position', None)
        rows.append(item)
    return rows


@management.get('/boundaries')
@require_user('admin', 'professor')
def list_boundaries():
    with read_snapshot() as db:
        return jsonify({'zones': _latest_zones(db)})


@management.get('/boundary')
@require_user('admin')
def boundary():
    zone = request.args.get('zone_key')
    with read_snapshot() as db:
        if zone:
            zone = valid_zone_key(zone)
            row = db.execute(dialect_sql(
                'SELECT * FROM boundaries WHERE zone_key=? AND active=1 ORDER BY created_at DESC,rowid DESC LIMIT 1',
                'SELECT * FROM boundaries WHERE zone_key=? AND active=1 ORDER BY created_at DESC,sequence DESC LIMIT 1'),
                (zone,)).fetchone()
        else:
            row = db.execute(dialect_sql(
                'SELECT * FROM boundaries WHERE active=1 ORDER BY created_at DESC,rowid DESC LIMIT 1',
                'SELECT * FROM boundaries WHERE active=1 ORDER BY created_at DESC,sequence DESC LIMIT 1')).fetchone()
        zones = _latest_zones(db)
    return jsonify({'boundary': _boundary_json(row) if row else None, 'zones': zones})


@management.post('/boundary')
@require_user('admin')
def set_boundary():
    data = body()
    label = text(data, 'label')
    zone_key = valid_zone_key(data.get('zone_key', 'campus'))
    shape = data.get('shape', 'circle')
    if shape not in ('circle', 'polygon'):
        raise ApiError('Boundary shape must be circle or polygon.')
    accuracy_limit = number(data, 'accuracy_limit_m', 1, 10000)
    polygon_json = None
    if shape == 'polygon':
        try:
            ring, lat, lon, radius = validate_polygon(data.get('polygon'))
        except ValueError as exc:
            raise ApiError(str(exc)) from exc
        polygon_json = json.dumps(ring, separators=(',', ':'))
    else:
        lat = number(data, 'latitude', -90, 90)
        lon = number(data, 'longitude', -180, 180)
        radius = number(data, 'radius_m', 1, 100000)
    identifier = uid()
    with transaction() as db:
        lock_resource(db, 'configuration', 'boundary')
        stamp = now()
        db.execute('''INSERT INTO boundaries(id,label,latitude,longitude,radius_m,accuracy_limit_m,created_by,created_at,zone_key,shape,polygon_json,active)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,1)''',
            (identifier, label, lat, lon, radius, accuracy_limit, g.user['id'], stamp, zone_key, shape, polygon_json))
        audit(db, g.user['id'], BOUNDARY_VERSION_CREATED, identifier,
              {'zone_key': zone_key, 'shape': shape}, stamp=stamp)
    return jsonify({'id': identifier, 'zone_key': zone_key, 'shape': shape,
                    'message': 'Boundary saved. Previously accepted attempts retain their boundary version.'}), 201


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
    offering_id = request.args.get('offering_id')
    if offering_id == 'none':
        clauses.append('s.offering_id IS NULL')
    elif offering_id:
        clauses.append('s.offering_id=?'); parameters.append(offering_id)
    if request.args.get('semester_id'):
        clauses.append('EXISTS(SELECT 1 FROM course_offerings o WHERE o.id=s.offering_id AND o.semester_id=?)')
        parameters.append(request.args['semester_id'])
    if session_id:
        clauses.append('s.id=?'); parameters.append(session_id)
        limit, offset = 1, 0
    if query:
        clauses.append("LOWER(s.title) LIKE ? ESCAPE '\\'"); parameters.append(pattern)
    if scope != 'all':
        clauses.append('s.archived_at IS NULL' if scope == 'active' else 's.archived_at IS NOT NULL')
    if g.user['role'] == 'professor':
        clauses.append('(s.professor_id=? OR EXISTS(SELECT 1 FROM offering_instructors oi WHERE oi.offering_id=s.offering_id AND oi.user_id=?))')
        parameters.extend([g.user['id'], g.user['id']])
    elif g.user['role'] == 'student':
        clauses.append('EXISTS(SELECT 1 FROM enrolments e WHERE e.session_id=s.id AND e.user_id=?)')
        parameters.append(g.user['id'])
    where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    order = ('CASE WHEN s.held_on IS NULL THEN 1 ELSE 0 END,s.held_on DESC,s.created_at DESC,s.id'
             if offering_id and offering_id != 'none' else 's.created_at DESC,s.id')
    with read_snapshot() as db:
        if offering_id and offering_id != 'none':
            offering_access(offering_id)
        if session_id:
            session_access(session_id)
        stamp = now()
        rows = db.execute('SELECT s.* FROM class_sessions s' + where + ' ORDER BY ' + order + ' LIMIT ? OFFSET ?',
                          (*parameters, limit+1, offset)).fetchall()
        page = page_info(rows, limit, offset)
        selected = rows[:limit]
        session_ids = [r['id'] for r in selected]
        windows_by_session = defaultdict(dict)
        contexts = {}
        assessments = {}
        student_reviews = {}
        if session_ids:
            s_ph = ','.join('?' for _ in session_ids)
            window_sql = dialect_sql(
                f'''SELECT * FROM (SELECT *, ROW_NUMBER() OVER(PARTITION BY session_id,stage ORDER BY created_at DESC,rowid DESC) AS position
                    FROM windows WHERE session_id IN ({s_ph})) AS ranked WHERE position=1''',
                f'''SELECT * FROM (SELECT *, ROW_NUMBER() OVER(PARTITION BY session_id,stage ORDER BY created_at DESC,sequence DESC) AS position
                    FROM windows WHERE session_id IN ({s_ph})) AS ranked WHERE position=1''')
            for w_row in db.execute(window_sql, session_ids):
                w = dict(w_row)
                w.pop('position', None)
                windows_by_session[w['session_id']][w['stage']] = w
            offering_ids = sorted({r['offering_id'] for r in selected if r['offering_id']})
            if offering_ids:
                o_ph = ','.join('?' for _ in offering_ids)
                for ctx in db.execute(f'''SELECT o.id,c.code,c.title AS course_title,o.section,t.label AS semester_label,
                    o.boundary_zone AS offering_boundary_zone,
                    p.code AS programme_code,p.name AS programme_name,p.level AS programme_level,
                    o.archived_at AS offering_archived,c.archived_at AS course_archived,t.archived_at AS semester_archived,
                    p.archived_at AS programme_archived
                    FROM course_offerings o JOIN courses c ON c.id=o.course_id
                    LEFT JOIN programmes p ON p.id=c.programme_id
                    JOIN semesters t ON t.id=o.semester_id
                    WHERE o.id IN ({o_ph})''', offering_ids):
                    contexts[ctx['id']] = dict(ctx)
            if g.user['role'] == 'student':
                assessments = assess_attendance_batch(db, [(g.user['id'], sid) for sid in session_ids], stamp=stamp)
                for rr in db.execute(f'''SELECT session_id,reason,open,created_at FROM review_requests
                    WHERE user_id=? AND session_id IN ({s_ph})''', (g.user['id'], *session_ids)):
                    student_reviews[rr['session_id']] = {'open': bool(rr['open']), 'reason': rr['reason'], 'created_at': rr['created_at']}
        result = []
        for row in selected:
            item = dict(row)
            latest_windows = []
            for window in windows_by_session[row['id']].values():
                window['open'] = not (window['cancelled'] or row['cancelled']) and window['closed_at'] is None and window['opens_at'] <= stamp < window['closes_at']
                latest_windows.append(window)
            item['windows'] = latest_windows
            item['course_archived'] = False
            if row['offering_id'] and row['offering_id'] in contexts:
                ctx = dict(contexts[row['offering_id']])
                ctx.pop('id', None)
                item['course'] = ctx
                item['course_archived'] = any(ctx[k] is not None for k in ('offering_archived', 'course_archived', 'semester_archived', 'programme_archived'))
            if g.user['role'] == 'student':
                item['attendance'], dirty = assessments[(g.user['id'], row['id'])]
                item['review_request'] = student_reviews.get(row['id'])
                if dirty:
                    changed.append(item)
            result.append(item)
    if changed:
        with transaction() as db:
            write_stamp = now()
            for item in changed:
                session_access(item['id'])
                item['attendance'] = derive(db, g.user['id'], item['id'], stamp=write_stamp)
            stamp = write_stamp
    return jsonify({'sessions': result, 'page': page, 'server_time': stamp})


@management.post('/sessions')
@require_user('professor', 'admin')
def add_session():
    data = body()
    professor = g.user['id'] if g.user['role'] == 'professor' else data.get('professor_id')
    identifier = uid()
    raw_offering = data.get('offering_id')
    if raw_offering is not None and not isinstance(raw_offering, str):
        raise ApiError('offering_id must be text.')
    offering_id = text(data, 'offering_id') if (isinstance(raw_offering, str) and raw_offering.strip()) else None
    held_on = iso_date(data, 'held_on') if offering_id else None
    title = text(data, 'title')
    raw_zone = data.get('boundary_zone')
    zone = valid_zone_key(raw_zone) if (isinstance(raw_zone, str) and raw_zone.strip()) else None
    with transaction() as db:
        structure_lock(db, False)
        if offering_id:
            offering = offering_access(offering_id, manage=True, writable=True, lock_offering=True)
            professor = offering['professor_id']
            if not offering['starts_on'] <= held_on <= offering['ends_on']:
                raise ApiError('Class date must be within the semester.')
        if zone is not None and zone != 'campus':
            if db.execute('SELECT 1 FROM boundaries WHERE zone_key=? AND active=1 LIMIT 1', (zone,)).fetchone() is None:
                raise ApiError('Selected boundary zone does not exist.', 400)
        if db.execute("SELECT 1 FROM users WHERE id=? AND role='professor' AND active=1", (professor,)).fetchone() is None:
            raise ApiError('Assign an active professor.')
        stamp = now()
        db.execute('''INSERT INTO class_sessions(id,title,professor_id,cancelled,created_at,offering_id,held_on,boundary_zone)
            VALUES(?,?,?,0,?,?,?,?)''', (identifier, title, professor, stamp, offering_id, held_on, zone))
        if offering_id:
            db.execute('''INSERT INTO enrolments(session_id,user_id) SELECT ?,ce.user_id FROM course_enrolments ce
                JOIN users u ON u.id=ce.user_id WHERE ce.offering_id=? AND ce.active=1 AND u.active=1''', (identifier, offering_id))
        audit(db, g.user['id'], SESSION_CREATED, identifier, {'offering_id': offering_id, 'boundary_zone': zone}, stamp=stamp)
    return jsonify({'id': identifier}), 201


@management.post('/sessions/<session_id>/edit')
@require_user('professor', 'admin')
def edit_session(session_id):
    data = body()
    title = text(data, 'title') if 'title' in data else None
    has_date = 'held_on' in data
    has_zone = 'boundary_zone' in data
    if title is None and not has_date and not has_zone:
        raise ApiError('Provide title, held_on or boundary_zone to update.')
    new_date = iso_date(data, 'held_on') if (has_date and data.get('held_on') not in (None, '')) else None
    new_zone = valid_zone_key(data['boundary_zone']) if (has_zone and data.get('boundary_zone') not in (None, '')) else None
    with transaction() as db:
        session = session_access(session_id, manage=True)
        session_course_open(session)
        if session['archived_at'] is not None:
            raise ApiError('Restore the archived session before editing it.', 409, 'SESSION_ARCHIVED')
        final_title = title if title is not None else session['title']
        final_date = new_date if has_date else session['held_on']
        final_zone = new_zone if has_zone else session['boundary_zone']
        if has_date and session['offering_id']:
            if final_date is None:
                raise ApiError('Course sessions require a class date.')
            sem = db.execute('''SELECT t.starts_on,t.ends_on FROM course_offerings o
                JOIN semesters t ON t.id=o.semester_id WHERE o.id=?''', (session['offering_id'],)).fetchone()
            if not sem['starts_on'] <= final_date <= sem['ends_on']:
                raise ApiError('Class date must be within the semester.')
        if has_zone and final_zone is not None and final_zone != 'campus':
            if db.execute('SELECT 1 FROM boundaries WHERE zone_key=? AND active=1 LIMIT 1', (final_zone,)).fetchone() is None:
                raise ApiError('Selected boundary zone does not exist.', 400)
        stamp = now()
        db.execute('UPDATE class_sessions SET title=?,held_on=?,boundary_zone=? WHERE id=?',
                   (final_title, final_date, final_zone, session_id))
        audit(db, g.user['id'], SESSION_UPDATED, session_id,
              {'title': final_title, 'held_on': final_date, 'boundary_zone': final_zone}, stamp=stamp)
    return jsonify({'ok': True})


@management.post('/sessions/<session_id>/cancel')
@require_user('professor', 'admin')
def cancel_session(session_id):
    reason = text(body(), 'reason', 300)
    with transaction() as db:
        session = session_access(session_id, manage=True)
        if session['cancelled']:
            return jsonify({'ok': True, 'unchanged': True})
        stamp = now()
        db.execute('UPDATE class_sessions SET cancelled=1 WHERE id=?', (session_id,))
        db.execute('UPDATE windows SET closed_at=COALESCE(closed_at,?),cancelled=1 WHERE session_id=?', (stamp, session_id))
        db.execute("UPDATE attempts SET status='CANCELLED',outcome='VERIFICATION_FAILED',review_required=1 WHERE session_id=? AND status='OPEN'", (session_id,))
        audit(db, g.user['id'], SESSION_CANCELLED, session_id, {'reason': reason}, stamp=stamp)
    return jsonify({'ok': True})


@management.post('/sessions/<session_id>/enrol')
@require_user('professor', 'admin')
def enrol(session_id):
    reference = text(body(), 'reference')
    lookup = get_db().execute("SELECT id FROM users WHERE reference=? AND role='student' AND active=1", (reference,)).fetchone()
    if lookup is None:
        raise ApiError('Active student reference not found.', 404)
    with transaction(extra_users=[lookup['id']]) as db:
        student = db.execute("SELECT id FROM users WHERE id=? AND role='student' AND active=1", (lookup['id'],)).fetchone()
        if student is None:
            raise ApiError('Active student reference not found.', 404)
        session = session_access(session_id, manage=True)
        session_course_open(session)
        if session['offering_id'] and not db.execute('SELECT 1 FROM course_enrolments WHERE offering_id=? AND user_id=? AND active=1', (session['offering_id'], student['id'])).fetchone():
            raise ApiError('Enrol the student in this course first.', 409)
        if session['archived_at'] is not None:
            raise ApiError('Restore the archived session before adding enrolments.', 409, 'SESSION_ARCHIVED')
        db.execute('INSERT INTO enrolments(session_id,user_id) VALUES(?,?) ON CONFLICT(session_id,user_id) DO NOTHING',
                   (session_id, student['id']))
        audit(db, g.user['id'], STUDENT_ENROLLED, session_id, {'student_id': student['id']})
    return jsonify({'ok': True})


@management.post('/sessions/<session_id>/sync-roster')
@require_user('professor', 'admin')
def sync_session_roster(session_id):
    with transaction() as db:
        session = session_access(session_id, manage=True)
        if not session['offering_id']:
            raise ApiError('This session is not linked to a course offering.', 409, 'NOT_COURSE_SESSION')
        session_course_open(session)
        if session['cancelled'] or session['archived_at'] is not None:
            raise ApiError('Session is cancelled or archived. Restore an archived session first.', 409, 'SESSION_UNAVAILABLE')
        stamp = now()
        cur = db.execute('''INSERT INTO enrolments(session_id,user_id)
            SELECT ?,ce.user_id FROM course_enrolments ce
            JOIN users u ON u.id=ce.user_id
            WHERE ce.offering_id=? AND ce.active=1 AND u.active=1
              AND NOT EXISTS(SELECT 1 FROM enrolments e WHERE e.session_id=? AND e.user_id=ce.user_id)
            ON CONFLICT(session_id,user_id) DO NOTHING''',
            (session_id, session['offering_id'], session_id))
        added = max(0, cur.rowcount or 0)
        enrolled_total = db.execute('SELECT count(*) FROM enrolments WHERE session_id=?', (session_id,)).fetchone()[0]
        audit(db, g.user['id'], SESSION_ROSTER_SYNCED, session_id,
              {'offering_id': session['offering_id'], 'added': added, 'enrolled': enrolled_total}, stamp=stamp)
    return jsonify({'ok': True, 'added': added, 'enrolled': enrolled_total, 'missing_course_students': 0})


@management.post('/sessions/<session_id>/windows')
@require_user('professor', 'admin')
def open_window(session_id):
    data = body()
    stage = text(data, 'stage')
    if stage not in ('START', 'END'):
        raise ApiError('Choose START or END.')
    duration = number(data, 'duration_seconds', 1, 86400)
    requested_open = number(data, 'opens_at') if 'opens_at' in data else None
    if requested_open is not None and requested_open < now() - 1:
        raise ApiError('Cannot backdate a checkpoint window.')
    identifier = uid()
    with transaction() as db:
        session = session_access(session_id, manage=True)
        session_course_open(session)
        if session['cancelled'] or session['archived_at'] is not None:
            raise ApiError('Session is cancelled or archived. Restore an archived session first.', 409, 'SESSION_UNAVAILABLE')
        stamp = now()
        opens_at = requested_open if requested_open is not None else stamp
        if opens_at < stamp - 1:
            raise ApiError('Cannot backdate a checkpoint window.')
        db.execute('UPDATE windows SET closed_at=? WHERE session_id=? AND stage=? AND closed_at IS NULL',
                   (stamp, session_id, stage))
        db.execute('INSERT INTO windows(id,session_id,stage,opens_at,closes_at,closed_at,cancelled,created_at) VALUES(?,?,?,?,?,NULL,0,?)',
                   (identifier, session_id, stage, opens_at, opens_at + duration, stamp))
        audit(db, g.user['id'], WINDOW_OPENED, identifier,
              {'stage': stage, 'opens_at': opens_at, 'duration_seconds': duration}, stamp=stamp)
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
        audit(db, g.user['id'], SESSION_ARCHIVED if archived else SESSION_RESTORED, session_id, stamp=stamp)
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
        stamp = now()
        db.execute('UPDATE windows SET closed_at=COALESCE(closed_at,?),cancelled=CASE WHEN cancelled=1 THEN 1 ELSE ? END WHERE id=?',
                   (stamp, int(cancel), window_id))
        if cancel:
            db.execute("UPDATE attempts SET status='CANCELLED',outcome='VERIFICATION_FAILED',review_required=1 WHERE window_id=? AND status='OPEN'", (window_id,))
        audit(db, g.user['id'], WINDOW_CANCELLED if cancel else WINDOW_CLOSED, window_id, stamp=stamp)
    return jsonify({'ok': True})


@management.get('/sessions/<session_id>/attendance')
@require_user('professor', 'admin')
def roster(session_id):
    limit, offset, query, pattern = page_request(100)
    changed = []
    with read_snapshot() as db:
        session = session_access(session_id, manage=True)
        stamp = now()
        students = db.execute('''SELECT u.id,u.reference,u.name,p.code AS programme_code,p.level AS programme_level,
            r.reason AS review_reason FROM users u JOIN enrolments e ON e.user_id=u.id
            LEFT JOIN programmes p ON p.id=u.programme_id
            LEFT JOIN review_requests r ON r.user_id=u.id AND r.session_id=e.session_id AND r.open=1
            WHERE e.session_id=? AND (LOWER(u.name) LIKE ? ESCAPE '\\' OR LOWER(u.reference) LIKE ? ESCAPE '\\')
            ORDER BY u.name,u.id LIMIT ? OFFSET ?''', (session_id, pattern, pattern, limit+1, offset)).fetchall()
        page = page_info(students, limit, offset)
        selected = students[:limit]
        assessments = assess_attendance_batch(db, [(s['id'], session_id) for s in selected], stamp=stamp)
        rows = []
        for student in selected:
            result, dirty = assessments[(student['id'], session_id)]
            row = {**dict(student), **result}
            rows.append(row)
            if dirty:
                changed.append(row)
        # Live full-session counts for the professor projector display.
        enrolled_total = db.execute('SELECT count(*) FROM enrolments WHERE session_id=?', (session_id,)).fetchone()[0]
        start_verified = db.execute('''SELECT count(DISTINCT user_id) FROM (
            SELECT user_id FROM checkpoints WHERE session_id=? AND stage='START'
            UNION SELECT user_id FROM in_person_verifications WHERE session_id=? AND stage='START') AS st''',
            (session_id, session_id)).fetchone()[0]
        end_verified = db.execute('''SELECT count(DISTINCT user_id) FROM (
            SELECT user_id FROM checkpoints WHERE session_id=? AND stage='END'
            UNION SELECT user_id FROM in_person_verifications WHERE session_id=? AND stage='END') AS en''',
            (session_id, session_id)).fetchone()[0]
        missing_course_students = 0
        if session['offering_id']:
            missing_course_students = db.execute('''SELECT count(*) FROM course_enrolments ce
                JOIN users u ON u.id=ce.user_id
                WHERE ce.offering_id=? AND ce.active=1 AND u.active=1
                  AND NOT EXISTS(SELECT 1 FROM enrolments e WHERE e.session_id=? AND e.user_id=ce.user_id)''',
                (session['offering_id'], session_id)).fetchone()[0]
    if changed:
        with transaction(extra_users=[row['id'] for row in changed]) as db:
            session_access(session_id, manage=True)
            write_stamp = now()
            for row in changed:
                row.update(derive(db, row['id'], session_id, stamp=write_stamp))
    return jsonify({'attendance': rows, 'page': page,
                    'summary': {'enrolled': enrolled_total, 'start_verified': start_verified,
                                'end_verified': end_verified, 'missing_course_students': missing_course_students}})


@management.post('/sessions/<session_id>/review-request')
@require_user('student')
def request_review(session_id):
    limited('review-request', g.user['id'], current_app.config['REVIEW_RATE_LIMIT'])
    reason = body().get('reason')
    if reason not in ('TECHNICAL_ISSUE', 'DISPUTED_RESULT', 'OTHER'):
        raise ApiError('Choose a review reason.')
    with transaction() as db:
        session_access(session_id)
        stamp = now()
        db.execute('''INSERT INTO review_requests(user_id,session_id,reason,open,created_at) VALUES(?,?,?,1,?)
            ON CONFLICT(user_id,session_id) DO UPDATE SET reason=excluded.reason,open=1,created_at=excluded.created_at''',
            (g.user['id'], session_id, reason, stamp))
        audit(db, g.user['id'], REVIEW_REQUESTED, session_id, {'reason': reason}, stamp=stamp)
        result = derive(db, g.user['id'], session_id, stamp=stamp)
    return jsonify({'attendance': result, 'message': 'Review requested. Confirmed records remain protected.'})


@management.get('/sessions/<session_id>/reviews')
@require_user('professor', 'admin')
def reviews(session_id):
    limit, offset, _, pattern = page_request(100)
    with read_snapshot() as db:
        session_access(session_id, manage=True)
        # Compatibility endpoint; roster pages include their own matching review reason.
        rows = db.execute('''SELECT r.user_id,u.reference,u.name,r.reason,r.created_at FROM review_requests r
            JOIN users u ON u.id=r.user_id WHERE r.session_id=? AND r.open=1
            AND (LOWER(u.name) LIKE ? ESCAPE '\\' OR LOWER(u.reference) LIKE ? ESCAPE '\\')
            ORDER BY u.name,u.id LIMIT ? OFFSET ?''', (session_id, pattern, pattern, limit+1, offset)).fetchall()
    return jsonify({'reviews': [dict(row) for row in rows[:limit]], 'page': page_info(rows, limit, offset)})


@management.post('/sessions/<session_id>/review')
@require_user('professor', 'admin')
def resolve_review(session_id):
    data = body()
    student = text(data, 'student_id')
    state, timing = data.get('state'), data.get('timing')
    if state not in ('PRESENT', 'ABSENT', 'PENDING_REVIEW') or timing not in (None, 'ON_TIME', 'LATE'):
        raise ApiError('Invalid reviewed result.')
    if state == 'PRESENT' and timing not in ('ON_TIME', 'LATE'):
        raise ApiError('PRESENT requires ON_TIME or LATE timing.')
    if state != 'PRESENT' and timing is not None:
        raise ApiError('Timing flag requires PRESENT.')
    reason = text(data, 'reason', 300)
    with transaction(extra_users=[student]) as db:
        session_access(session_id, manage=True)
        if db.execute('SELECT 1 FROM enrolments WHERE user_id=? AND session_id=?', (student, session_id)).fetchone() is None:
            raise ApiError('Student is not enrolled.', 404)
        stamp = now()
        previous = derive(db, student, session_id, stamp=stamp)
        db.execute('''INSERT INTO attendance(user_id,session_id,state,timing,locked,updated_at) VALUES(?,?,?,?,1,?)
            ON CONFLICT(user_id,session_id) DO UPDATE SET state=excluded.state,timing=excluded.timing,
            locked=1,updated_at=excluded.updated_at''',
            (student, session_id, state, timing, stamp))
        db.execute('UPDATE review_requests SET open=0 WHERE user_id=? AND session_id=?', (student, session_id))
        audit(db, g.user['id'], ATTENDANCE_REVIEWED, session_id,
              {'student_id': student, 'reason': reason, 'previous': previous, 'new': {'state': state, 'timing': timing}}, stamp=stamp)
    return jsonify({'ok': True})


_ACTION_TO_CATEGORY = ACTION_TO_CATEGORY


@management.get('/audit')
@require_user('admin')
def audit_log():
    limit, offset, query, pattern = page_request(default=50)
    category = (request.args.get('category') or '').strip().lower()
    if category and category != 'all' and category not in AUDIT_CATEGORIES:
        raise ApiError('Invalid audit category.')
    clauses, values = [], []
    if category and category != 'all':
        cat_actions = AUDIT_CATEGORIES[category]
        clauses.append('a.action IN (' + ','.join('?' for _ in cat_actions) + ')')
        values.extend(cat_actions)
    if request.args.get('action'):
        clauses.append('a.action=?'); values.append(request.args['action'].strip())
    if request.args.get('actor_id'):
        clauses.append('a.actor_id=?'); values.append(request.args['actor_id'].strip())
    if request.args.get('target'):
        clauses.append('a.target=?'); values.append(request.args['target'].strip())
    if query:
        clauses.append("(LOWER(a.action) LIKE ? ESCAPE '\\' OR LOWER(a.target) LIKE ? ESCAPE '\\' OR LOWER(a.details) LIKE ? ESCAPE '\\')")
        values.extend((pattern, pattern, pattern))
    where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    with read_snapshot() as db:
        rows = db.execute('''SELECT a.*, u.reference AS actor_reference, u.name AS actor_name
            FROM audit a LEFT JOIN users u ON u.id=a.actor_id''' + where +
            ' ORDER BY a.id DESC LIMIT ? OFFSET ?', (*values, limit+1, offset)).fetchall()
        counts_raw = db.execute('SELECT action, COUNT(*) AS cnt FROM audit GROUP BY action').fetchall()
    category_counts = {cat: 0 for cat in AUDIT_CATEGORIES}
    total = 0
    for r in counts_raw:
        total += r['cnt']
        cat = _ACTION_TO_CATEGORY.get(r['action'])
        if cat:
            category_counts[cat] += r['cnt']
    category_counts['all'] = total
    items = []
    for row in rows[:limit]:
        entry = dict(row)
        entry['category'] = _ACTION_TO_CATEGORY.get(entry['action'], 'other')
        items.append(entry)
    return jsonify({
        'audit': items,
        'categories': list(AUDIT_CATEGORIES.keys()),
        'category_counts': category_counts,
        'page': page_info(rows, limit, offset),
    })
