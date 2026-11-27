"""Bulk CSV provisioning/enrolment, formula-safe CSV exports and student data export."""
import csv
import io
import sqlite3

from flask import Blueprint, Response, current_app, g, jsonify, request

from .academics import offering_access, record_query
from .attendance import assess_attendance_batch
from .auth import create_user
from .common import ApiError, audit, body, now, require_user, session_access
from .db import get_db, read_snapshot, transaction

bulk_api = Blueprint('v3_bulk', __name__, url_prefix='/api/v3')

MAX_BULK_ROWS = 500


def _csv_cell(value):
    text = '' if value is None else str(value)
    if text and text[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + text
    return text


def _csv_response(filename, headers, rows):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow([_csv_cell(v) for v in row])
    return Response(
        buffer.getvalue(),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


def _parse_bulk_users(data):
    if 'rows' in data:
        raw_rows = data['rows']
        if not isinstance(raw_rows, list):
            raise ApiError('rows must be a list.')
        parsed = []
        for idx, item in enumerate(raw_rows, start=1):
            if not isinstance(item, dict):
                raise ApiError(f'Row {idx} must be an object.')
            parsed.append((item.get('reference'), item.get('name'), item.get('role', 'student')))
        return parsed
    csv_text = data.get('csv')
    if not isinstance(csv_text, str) or not csv_text.strip():
        raise ApiError('Provide csv text or rows list.')
    reader = csv.reader(io.StringIO(csv_text.strip()))
    rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not rows:
        raise ApiError('CSV contains no user rows.')
    first = [cell.strip().lower() for cell in rows[0]]
    if first[:2] == ['reference', 'name']:
        rows = rows[1:]
    parsed = []
    for idx, row in enumerate(rows, start=1):
        if len(row) < 2 or len(row) > 3:
            raise ApiError(f'CSV row {idx} must have 2 or 3 columns: reference, name[, role].')
        parsed.append((row[0], row[1], row[2] if len(row) == 3 and row[2].strip() else 'student'))
    return parsed


@bulk_api.post('/users/bulk')
@require_user('admin')
def bulk_provision_users():
    data = body()
    parsed = _parse_bulk_users(data)
    if not 1 <= len(parsed) <= MAX_BULK_ROWS:
        raise ApiError(f'Bulk provisioning accepts between 1 and {MAX_BULK_ROWS} users per request.')
    ttl = data.get('ttl_seconds')
    skip_existing = bool(data.get('skip_existing', False))
    cleaned = []
    seen = set()
    for idx, (ref, name, role) in enumerate(parsed, start=1):
        if not isinstance(ref, str) or not ref.strip() or len(ref.strip()) > 120:
            raise ApiError(f'Row {idx}: invalid reference.')
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ApiError(f'Row {idx}: invalid name.')
        role_val = role.strip().lower() if isinstance(role, str) else ''
        if role_val not in ('student', 'professor', 'admin'):
            raise ApiError(f'Row {idx}: role must be student, professor or admin.')
        ref_val = ref.strip()
        if ref_val in seen:
            raise ApiError(f'Duplicate reference in batch: {ref_val}')
        seen.add(ref_val)
        cleaned.append((ref_val, name.strip(), role_val))
    created, skipped = [], []
    with transaction() as db:
        stamp = now()
        for ref_val, name_val, role_val in cleaned:
            exists = db.execute('SELECT id FROM users WHERE reference=?', (ref_val,)).fetchone()
            if exists is not None:
                if skip_existing:
                    skipped.append(ref_val)
                    continue
                raise ApiError(f'Reference already exists: {ref_val}', 409, 'CONFLICT')
            try:
                user_id, invitation = create_user(db, ref_val, name_val, role_val, g.user['id'], ttl=ttl, stamp=stamp)
            except sqlite3.IntegrityError as exc:
                raise ApiError(f'Reference conflict: {ref_val}', 409, 'CONFLICT') from exc
            created.append({'id': user_id, 'reference': ref_val, 'name': name_val, 'role': role_val, 'invitation': invitation})
        audit(db, g.user['id'], 'USERS_BULK_PROVISIONED', 'users',
              {'created_count': len(created), 'skipped_count': len(skipped)}, stamp=stamp)
    effective_ttl = int(ttl if ttl is not None else current_app.config.get('INVITATION_TTL_SECONDS', 900))
    return jsonify({'created': created, 'skipped': skipped, 'expires_in': effective_ttl}), 201


def _parse_references(data):
    if 'references' in data:
        refs = data['references']
        if not isinstance(refs, list):
            raise ApiError('references must be a list.')
        return [r.strip() if isinstance(r, str) else '' for r in refs]
    csv_text = data.get('csv')
    if not isinstance(csv_text, str) or not csv_text.strip():
        raise ApiError('Provide csv text or references list.')
    reader = csv.reader(io.StringIO(csv_text.strip()))
    refs = []
    for idx, row in enumerate(reader):
        if not row or not row[0].strip():
            continue
        val = row[0].strip()
        if idx == 0 and val.lower() in ('reference', 'student_reference', 'student_id'):
            continue
        refs.append(val)
    return refs


@bulk_api.post('/offerings/<identifier>/enrol/bulk')
@require_user('admin', 'professor')
def bulk_enrol_course(identifier):
    data = body()
    refs = _parse_references(data)
    unique_refs = list(dict.fromkeys(r for r in refs if r))
    if not 1 <= len(unique_refs) <= MAX_BULK_ROWS:
        raise ApiError(f'Bulk enrolment accepts between 1 and {MAX_BULK_ROWS} unique references per request.')
    if any(len(r) > 120 for r in unique_refs):
        raise ApiError('Student references must be at most 120 characters.')
    strict = bool(data.get('strict', False))
    ph = ','.join('?' for _ in unique_refs)
    pre_rows = get_db().execute(f"SELECT id,reference FROM users WHERE role='student' AND reference IN ({ph})", unique_refs).fetchall()
    extra = [r['id'] for r in pre_rows]
    enrolled, missing = [], []
    with transaction(extra_users=extra) as db:
        offering_access(identifier, manage=True, writable=True, lock_offering=True)
        found = {r['reference']: r['id'] for r in db.execute(
            f"SELECT id,reference FROM users WHERE role='student' AND active=1 AND reference IN ({ph})", unique_refs)}
        stamp = now()
        for ref in unique_refs:
            student_id = found.get(ref)
            if student_id is None:
                missing.append(ref)
                continue
            db.execute('''INSERT INTO course_enrolments(offering_id,user_id,active,joined_at,updated_at) VALUES(?,?,1,?,?)
                ON CONFLICT(offering_id,user_id) DO UPDATE SET active=1,updated_at=excluded.updated_at''',
                (identifier, student_id, stamp, stamp))
            enrolled.append(ref)
        if strict and missing:
            raise ApiError('Active student references not found: ' + ', '.join(missing[:10]), 404, 'NOT_FOUND')
        audit(db, g.user['id'], 'COURSE_BULK_ENROLLED', identifier,
              {'enrolled_count': len(enrolled), 'missing_count': len(missing)}, stamp=stamp)
    return jsonify({'ok': True, 'enrolled': enrolled, 'missing': missing})


@bulk_api.get('/sessions/<session_id>/attendance.csv')
@require_user('professor', 'admin')
def export_session_csv(session_id):
    with read_snapshot() as db:
        session = session_access(session_id, manage=True)
        stamp = now()
        students = db.execute('''SELECT u.id,u.reference,u.name,r.reason AS review_reason FROM users u JOIN enrolments e ON e.user_id=u.id
            LEFT JOIN review_requests r ON r.user_id=u.id AND r.session_id=e.session_id AND r.open=1
            WHERE e.session_id=? ORDER BY u.reference,u.id''', (session_id,)).fetchall()
        assessments = assess_attendance_batch(db, [(s['id'], session_id) for s in students], stamp=stamp)
    rows = []
    for student in students:
        att, _ = assessments[(student['id'], session_id)]
        rows.append([
            student['reference'],
            student['name'],
            ' + '.join(att['checkpoints']),
            ' + '.join(att.get('in_person_stages') or []),
            att['state'] or 'INCOMPLETE',
            att['timing'] or '',
            'yes' if att['confirmed'] else 'no',
            student['review_reason'] or '',
        ])
    safe_id = ''.join(ch for ch in session['id'] if ch.isalnum() or ch in '-_')[:32]
    return _csv_response(
        f'session-{safe_id}-attendance.csv',
        ['reference', 'name', 'checkpoints', 'in_person_stages', 'state', 'timing', 'confirmed', 'open_review_reason'],
        rows,
    )


@bulk_api.get('/offerings/<identifier>/register.csv')
@require_user('admin', 'professor')
def export_register_csv(identifier):
    with read_snapshot() as db:
        offering = offering_access(identifier)
        clauses = ['s.offering_id=?']; args = [identifier]
        if g.user['role'] == 'professor':
            clauses.append('(s.professor_id=? OR EXISTS(SELECT 1 FROM offering_instructors oi WHERE oi.offering_id=s.offering_id AND oi.user_id=?))')
            args.extend([g.user['id'], g.user['id']])
        scope = ' AND '.join(clauses)
        sessions = list(db.execute(
            'SELECT s.id,s.title,s.held_on FROM class_sessions s WHERE ' + scope +
            ' ORDER BY CASE WHEN s.held_on IS NULL THEN 1 ELSE 0 END,s.held_on ASC,s.created_at ASC,s.id', args))
        users = list(db.execute(
            '''SELECT DISTINCT u.id,u.reference,u.name FROM users u JOIN enrolments e ON e.user_id=u.id
               JOIN class_sessions s ON s.id=e.session_id WHERE ''' + scope + ' ORDER BY u.reference,u.id', args))
        grid = {}
        if sessions and users:
            stamp = now()
            where = ['s.id IN (' + ','.join('?' for _ in sessions) + ')',
                     'e.user_id IN (' + ','.join('?' for _ in users) + ')']
            for r in db.execute(record_query(where), [stamp, stamp, stamp, *[s['id'] for s in sessions], *[u['id'] for u in users]]):
                grid[(r['user_id'], r['session_id'])] = dict(r)
    headers = ['reference', 'name', 'classes_enrolled', 'present', 'late_subset_of_present', 'reviewed_absent', 'pending_review', 'incomplete']
    headers += [f"{s['held_on'] or 'undated'} | {s['title']}" for s in sessions]
    rows = []
    for u in users:
        enrolled_count = present = late = absent = pending = incomplete = 0
        cells = []
        for s in sessions:
            rec = grid.get((u['id'], s['id']))
            if rec is None:
                cells.append('NOT_ENROLLED')
                continue
            enrolled_count += 1
            res = rec['result']
            if res == 'PRESENT':
                present += 1
                if rec['timing'] == 'LATE':
                    late += 1
                cells.append(f"PRESENT ({rec['timing']})" if rec['timing'] else 'PRESENT')
            elif res == 'ABSENT':
                absent += 1
                cells.append('ABSENT')
            elif res == 'PENDING_REVIEW':
                pending += 1
                cells.append('PENDING_REVIEW')
            else:
                incomplete += 1
                cells.append('START_ONLY' if rec['start_stage'] else ('END_AWAITING_START' if rec['end_stage'] else 'INCOMPLETE'))
        rows.append([u['reference'], u['name'], enrolled_count, present, late, absent, pending, incomplete, *cells])
    safe_code = ''.join(ch for ch in f"{offering['code']}-{offering['section']}" if ch.isalnum() or ch in '-_')[:40]
    return _csv_response(f'register-{safe_code}.csv', headers, rows)


@bulk_api.get('/me/export')
@require_user()
def personal_data_export():
    """Self-service privacy export of the authenticated user's own stored metadata (no raw coordinates/keys)."""
    user_id = g.user['id']
    with read_snapshot() as db:
        profile = dict(db.execute('SELECT id,reference,name,role,active,created_at FROM users WHERE id=?', (user_id,)).fetchone())
        creds = [dict(r) for r in db.execute(
            'SELECT id,label,backed_up,revoked,created_at,last_used_at,revoked_at FROM credentials WHERE user_id=? ORDER BY created_at DESC',
            (user_id,))]
        courses = [dict(r) for r in db.execute('''SELECT o.id AS offering_id,c.code,c.title,t.label AS semester,o.section,ce.active,ce.joined_at,ce.updated_at
            FROM course_enrolments ce JOIN course_offerings o ON o.id=ce.offering_id
            JOIN courses c ON c.id=o.course_id JOIN semesters t ON t.id=o.semester_id
            WHERE ce.user_id=? ORDER BY t.starts_on DESC,c.code''', (user_id,))]
        enrolments = [dict(r) for r in db.execute('''SELECT s.id AS session_id,s.title,s.held_on,s.offering_id,s.cancelled,s.archived_at
            FROM enrolments e JOIN class_sessions s ON s.id=e.session_id WHERE e.user_id=? ORDER BY s.created_at DESC''', (user_id,))]
        stamp = now()
        att_map = assess_attendance_batch(db, [(user_id, s['session_id']) for s in enrolments], stamp=stamp)
        reviews = {r['session_id']: dict(r) for r in db.execute(
            'SELECT session_id,reason,open,created_at FROM review_requests WHERE user_id=?', (user_id,))}
        attempts = [dict(r) for r in db.execute('''SELECT id,session_id,stage,accepted_at,deadline,status,outcome,geofence_result,completed_at
            FROM attempts WHERE user_id=? ORDER BY accepted_at DESC''', (user_id,))]
        for item in enrolments:
            item['attendance'], _ = att_map[(user_id, item['session_id'])]
            item['review_request'] = reviews.get(item['session_id'])
    section = (request.args.get('section') or '').strip().lower()
    fmt = (request.args.get('format') or 'json').strip().lower()
    valid_sections = ('', 'all', 'profile', 'credentials', 'courses', 'sessions', 'attempts')
    if section not in valid_sections:
        raise ApiError('Invalid export section.')
    if fmt not in ('json', 'csv'):
        raise ApiError('Export format must be json or csv.')
    with transaction() as db:
        audit(db, user_id, 'PERSONAL_DATA_EXPORTED', user_id, {'section': section or 'all', 'format': fmt})
    safe_ref = ''.join(ch for ch in profile['reference'] if ch.isalnum() or ch in '-_')[:32] or 'account'
    if fmt == 'csv':
        target_section = section if section and section != 'all' else 'sessions'
        if target_section == 'profile':
            return _csv_response(f'{safe_ref}-profile.csv',
                ['reference', 'name', 'role', 'active', 'created_at'],
                [[profile['reference'], profile['name'], profile['role'], 'yes' if profile['active'] else 'no', profile['created_at']]])
        if target_section == 'credentials':
            return _csv_response(f'{safe_ref}-passkeys.csv',
                ['id', 'label', 'type', 'status', 'created_at', 'last_used_at'],
                [[c['id'][:16], c['label'], 'synced' if c['backed_up'] else 'device-bound',
                  'revoked' if c['revoked'] else 'active', c['created_at'], c['last_used_at'] or ''] for c in creds])
        if target_section == 'courses':
            return _csv_response(f'{safe_ref}-courses.csv',
                ['semester', 'code', 'title', 'section', 'status', 'joined_at'],
                [[c['semester'], c['code'], c['title'], c['section'], 'enrolled' if c['active'] else 'withdrawn', c['joined_at']] for c in courses])
        if target_section == 'attempts':
            return _csv_response(f'{safe_ref}-attempts.csv',
                ['session_id', 'stage', 'status', 'outcome', 'geofence_result', 'accepted_at', 'completed_at'],
                [[a['session_id'], a['stage'], a['status'], a['outcome'] or '', a['geofence_result'] or '',
                  a['accepted_at'], a['completed_at'] or ''] for a in attempts])
        return _csv_response(f'{safe_ref}-attendance.csv',
            ['held_on', 'title', 'checkpoints', 'state', 'timing', 'confirmed', 'review_reason'],
            [[s['held_on'] or '', s['title'], ' + '.join(s['attendance']['checkpoints']),
              s['attendance']['state'] or 'INCOMPLETE', s['attendance']['timing'] or '',
              'yes' if s['attendance']['confirmed'] else 'no',
              (s['review_request']['reason'] if s.get('review_request') else '')] for s in enrolments])
    payload = {
        'exported_at': stamp,
        'privacy_note': 'Raw student coordinates and biometric data are never collected or stored by this application.',
        'profile': profile,
        'credentials': creds,
        'course_enrolments': courses,
        'sessions': enrolments,
        'attempt_outcomes': attempts,
    }
    if section and section != 'all':
        key_map = {'profile': 'profile', 'credentials': 'credentials', 'courses': 'course_enrolments',
                   'sessions': 'sessions', 'attempts': 'attempt_outcomes'}
        return jsonify({'exported_at': stamp, 'section': section, 'privacy_note': payload['privacy_note'],
                        key_map[section]: payload[key_map[section]]})
    return jsonify(payload)
