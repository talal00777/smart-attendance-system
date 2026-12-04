"""Bulk CSV provisioning/enrolment, formula-safe CSV exports and student data export."""
import csv
import io
import sqlite3
import threading

from flask import Blueprint, Response, current_app, g, jsonify, request

from .academics import check_course_enrolment_rules, offering_access, record_query, valid_programme_code, valid_programme_level
from .attendance import assess_attendance_batch
from .audit_events import COURSE_BULK_ENROLLED, PERSONAL_DATA_EXPORTED, USERS_BULK_PROVISIONED
from .auth import create_user
from .common import ApiError, audit, body, limited, now, page_info, require_user, session_access
from .db import close_db, get_db, read_snapshot, transaction

bulk_api = Blueprint('v3_bulk', __name__, url_prefix='/api/v3')

MAX_BULK_ROWS = 500
_CSV_STREAM_CHUNK_ROWS = 200
_REGISTER_SESSION_CHUNK = 200
_REGISTER_STUDENT_CHUNK = 50
_SEM_INIT_LOCK = threading.Lock()


def _csv_cell(value):
    text = '' if value is None else str(value)
    if text and (text[0] in ('=', '+', '-', '@', '\t', '\r', '\n')
                 or text.lstrip()[:1] in ('=', '+', '-', '@')):
        return "'" + text
    return text


def _safe_filename(filename):
    cleaned = ''.join(ch for ch in str(filename or '') if ch.isalnum() or ch in '._-').strip('.')
    if not cleaned:
        return 'export.csv'
    if not cleaned.lower().endswith('.csv'):
        cleaned = f'{cleaned}.csv'
    return cleaned[:100]


def _csv_response(filename, headers, rows, *, on_close=None, chunk_size=_CSV_STREAM_CHUNK_ROWS):
    safe_name = _safe_filename(filename)
    header_row = [_csv_cell(h) for h in headers]

    def generate():
        try:
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            writer.writerow(header_row)
            buffered = 0
            for row in rows:
                writer.writerow([_csv_cell(v) for v in row])
                buffered += 1
                if buffered >= chunk_size:
                    yield buffer.getvalue()
                    buffer.seek(0)
                    buffer.truncate(0)
                    buffered = 0
            remaining = buffer.getvalue()
            if remaining:
                yield remaining
        finally:
            if on_close is not None:
                on_close()

    response = Response(
        generate(),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': f'attachment; filename="{safe_name}"'},
    )
    if on_close is not None:
        response.call_on_close(on_close)
    return response


def _export_semaphore():
    limit = current_app.config['EXPORT_MAX_CONCURRENT']
    with _SEM_INIT_LOCK:
        sem = current_app.extensions.get('export_semaphore')
        configured = current_app.extensions.get('_export_semaphore_limit')
        if sem is None or (configured is not None and configured != limit):
            sem = threading.BoundedSemaphore(limit)
            current_app.extensions['export_semaphore'] = sem
            current_app.extensions['_export_semaphore_limit'] = limit
        return sem


def _acquire_export_slot():
    sem = _export_semaphore()
    if not sem.acquire(blocking=False):
        return None
    released = False
    release_lock = threading.Lock()

    def release_once():
        nonlocal released
        with release_lock:
            if not released:
                released = True
                sem.release()

    return release_once


def _export_busy_response():
    return (
        jsonify({'state': 'EXPORT_BUSY', 'message': 'Too many exports are currently running. Retry shortly.'}),
        503,
        {'Retry-After': '1'},
    )


def _optional_int_arg(name, minimum, maximum=None):
    raw = request.args.get(name)
    if raw is None or raw == '':
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise ApiError(f'{name} must be an integer.') from exc
    if value < minimum or (maximum is not None and value > maximum):
        if maximum is not None:
            raise ApiError(f'{name} must be between {minimum} and {maximum}.')
        raise ApiError(f'{name} must be at least {minimum}.')
    return value


def _parse_bulk_users(data):
    if 'rows' in data:
        raw_rows = data['rows']
        if not isinstance(raw_rows, list):
            raise ApiError('rows must be a list.')
        parsed = []
        for idx, item in enumerate(raw_rows, start=1):
            if not isinstance(item, dict):
                raise ApiError(f'Row {idx} must be an object.')
            parsed.append((
                item.get('reference'),
                item.get('name'),
                item.get('role', 'student'),
                item.get('programme_id'),
                item.get('programme_code'),
                item.get('level'),
            ))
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
        if len(row) < 2 or len(row) > 5 or len(row) == 4:
            raise ApiError(f'CSV row {idx} must have 2, 3, or 5 columns: reference, name[, role[, programme_code, level]].')
        role = row[2] if len(row) >= 3 and row[2].strip() else 'student'
        p_code = row[3].strip() if len(row) == 5 and row[3].strip() else None
        p_level = row[4].strip() if len(row) == 5 and row[4].strip() else None
        parsed.append((row[0], row[1], role, None, p_code, p_level))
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
    raw_default_pid = data.get('programme_id')
    if isinstance(raw_default_pid, str):
        default_pid = raw_default_pid.strip() or None
    elif raw_default_pid is None:
        default_pid = None
    else:
        raise ApiError('programme_id must be text.')
    cleaned = []
    seen = set()
    for idx, (ref, name, role, row_pid, p_code, p_level) in enumerate(parsed, start=1):
        if not isinstance(ref, str) or not ref.strip() or len(ref.strip()) > 120:
            raise ApiError(f'Row {idx}: invalid reference.')
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ApiError(f'Row {idx}: invalid name.')
        role_val = role.strip().lower() if isinstance(role, str) else ''
        if role_val not in ('student', 'professor', 'admin'):
            raise ApiError(f'Row {idx}: role must be student, professor or admin.')
        if bool(p_code) != bool(p_level):
            raise ApiError(f'Row {idx}: provide both programme_code and level together.')
        norm_code = valid_programme_code(p_code) if p_code else None
        norm_level = valid_programme_level(p_level) if p_level else None
        norm_pid = row_pid.strip() or None if isinstance(row_pid, str) else row_pid
        if norm_pid is not None and not isinstance(norm_pid, str):
            raise ApiError(f'Row {idx}: invalid programme_id.')
        ref_val = ref.strip()
        if ref_val in seen:
            raise ApiError(f'Duplicate reference in batch: {ref_val}')
        seen.add(ref_val)
        cleaned.append((ref_val, name.strip(), role_val, norm_pid, norm_code, norm_level))
    created, skipped = [], []
    with transaction() as db:
        stamp = now()
        if default_pid is not None:
            if db.execute('SELECT 1 FROM programmes WHERE id=? AND archived_at IS NULL', (default_pid,)).fetchone() is None:
                raise ApiError('Select an active programme.')
        prog_cache = {
            (r['code'], r['level']): r['id']
            for r in db.execute('SELECT id,code,level FROM programmes WHERE archived_at IS NULL')
        }
        for ref_val, name_val, role_val, row_pid, norm_code, norm_level in cleaned:
            exists = db.execute('SELECT id FROM users WHERE reference=?', (ref_val,)).fetchone()
            if exists is not None:
                if skip_existing:
                    skipped.append(ref_val)
                    continue
                raise ApiError(f'Reference already exists: {ref_val}', 409, 'CONFLICT')
            effective_pid = row_pid
            if effective_pid is None and norm_code and norm_level:
                effective_pid = prog_cache.get((norm_code, norm_level))
                if effective_pid is None:
                    raise ApiError(f'Active programme not found: {norm_level} {norm_code}.', 404, 'NOT_FOUND')
            if effective_pid is None and role_val == 'student':
                effective_pid = default_pid
            try:
                user_id, invitation = create_user(
                    db, ref_val, name_val, role_val, g.user['id'],
                    ttl=ttl, stamp=stamp, programme_id=effective_pid,
                )
            except sqlite3.IntegrityError as exc:
                raise ApiError(f'Reference conflict: {ref_val}', 409, 'CONFLICT') from exc
            created.append({
                'id': user_id, 'reference': ref_val, 'name': name_val, 'role': role_val,
                'programme_id': effective_pid, 'invitation': invitation,
            })
        audit(db, g.user['id'], USERS_BULK_PROVISIONED, 'users',
              {'created_count': len(created), 'skipped_count': len(skipped), 'programme_id': default_pid}, stamp=stamp)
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
    allow_cross = data.get('allow_cross_programme', False)
    if type(allow_cross) is not bool:
        raise ApiError('allow_cross_programme must be a boolean.')
    override_reason = data.get('override_reason')
    if allow_cross and g.user['role'] != 'admin':
        raise ApiError('Only an administrator can approve a cross-programme elective override.', 403, 'FORBIDDEN')
    ph = ','.join('?' for _ in unique_refs)
    pre_rows = get_db().execute(f"SELECT id,reference FROM users WHERE role='student' AND reference IN ({ph})", unique_refs).fetchall()
    extra = [r['id'] for r in pre_rows]
    enrolled, missing, rejected = [], [], []
    cross_count = 0
    with transaction(extra_users=extra) as db:
        offering = offering_access(identifier, manage=True, writable=True, lock_offering=True)
        found = {r['reference']: r for r in db.execute(
            f"SELECT id,reference,programme_id FROM users WHERE role='student' AND active=1 AND reference IN ({ph})", unique_refs)}
        stamp = now()
        for ref in unique_refs:
            student_row = found.get(ref)
            if student_row is None:
                missing.append(ref)
                continue
            cross_programme, err_code, err_msg = check_course_enrolment_rules(
                db, offering, student_row, allow_cross_programme=allow_cross, override_reason=override_reason,
            )
            if err_code is not None:
                rejected.append({'reference': ref, 'code': err_code, 'reason': err_msg})
                continue
            db.execute('''INSERT INTO course_enrolments(offering_id,user_id,active,joined_at,updated_at,cross_programme) VALUES(?,?,1,?,?,?)
                ON CONFLICT(offering_id,user_id) DO UPDATE SET active=1,updated_at=excluded.updated_at,cross_programme=excluded.cross_programme''',
                (identifier, student_row['id'], stamp, stamp, cross_programme))
            enrolled.append(ref)
            if cross_programme:
                cross_count += 1
        if strict and missing:
            raise ApiError('Active student references not found: ' + ', '.join(missing[:10]), 404, 'NOT_FOUND')
        if strict and rejected:
            first = rejected[0]
            status = 400 if first['code'] == 'OVERRIDE_REASON_REQUIRED' else 409
            raise ApiError(f"{first['reference']}: {first['reason']}", status, first['code'])
        details = {'enrolled_count': len(enrolled), 'missing_count': len(missing), 'rejected_count': len(rejected)}
        if cross_count:
            details['cross_programme_count'] = cross_count
            details['override_reason'] = override_reason.strip()
        audit(db, g.user['id'], COURSE_BULK_ENROLLED, identifier, details, stamp=stamp)
    return jsonify({'ok': True, 'enrolled': enrolled, 'missing': missing, 'rejected': rejected})


@bulk_api.get('/sessions/<session_id>/attendance.csv')
@require_user('professor', 'admin')
def export_session_csv(session_id):
    max_students = current_app.config['EXPORT_MAX_STUDENTS']
    raw_limit = _optional_int_arg('limit', 1, max_students)
    raw_offset = _optional_int_arg('offset', 0, 1_000_000)
    sliced = raw_limit is not None or raw_offset is not None
    eff_limit = raw_limit if raw_limit is not None else max_students
    eff_offset = raw_offset if raw_offset is not None else 0

    limited('export', g.user['id'], current_app.config['EXPORT_RATE_LIMIT'])
    release_once = _acquire_export_slot()
    if release_once is None:
        return _export_busy_response()

    try:
        with read_snapshot() as db:
            session = session_access(session_id, manage=True)
            total = db.execute('SELECT count(*) FROM enrolments WHERE session_id=?', (session_id,)).fetchone()[0]
            if not sliced and total > max_students:
                raise ApiError(
                    f'Session export has {total} enrolled students (maximum {max_students} per request). '
                    'Pass limit and offset query parameters to export in pages.',
                    413,
                    'EXPORT_TOO_LARGE',
                )
            stamp = now()
            students = db.execute('''SELECT u.id,u.reference,u.name,p.code AS programme_code,p.level AS programme_level,
                    r.reason AS review_reason
                FROM users u JOIN enrolments e ON e.user_id=u.id
                LEFT JOIN programmes p ON p.id=u.programme_id
                LEFT JOIN review_requests r ON r.user_id=u.id AND r.session_id=e.session_id AND r.open=1
                WHERE e.session_id=? ORDER BY u.reference,u.id LIMIT ? OFFSET ?''',
                (session_id, eff_limit, eff_offset)).fetchall()
            assessments = assess_attendance_batch(db, [(s['id'], session_id) for s in students], stamp=stamp)
        rows = []
        for student in students:
            att, _ = assessments[(student['id'], session_id)]
            prog = f"{student['programme_level']} {student['programme_code']}" if student['programme_code'] else ''
            rows.append([
                student['reference'],
                student['name'],
                ' + '.join(att['checkpoints']),
                ' + '.join(att.get('in_person_stages') or []),
                att['state'] or 'INCOMPLETE',
                att['timing'] or '',
                'yes' if att['confirmed'] else 'no',
                student['review_reason'] or '',
                prog,
            ])
        safe_id = ''.join(ch for ch in session['id'] if ch.isalnum() or ch in '-_')[:32]
        close_db()
        return _csv_response(
            f'session-{safe_id}-attendance.csv',
            ['reference', 'name', 'checkpoints', 'in_person_stages', 'state', 'timing', 'confirmed', 'open_review_reason', 'programme'],
            rows,
            on_close=release_once,
        )
    except BaseException:
        release_once()
        raise


@bulk_api.get('/offerings/<identifier>/register.csv')
@require_user('admin', 'professor')
def export_register_csv(identifier):
    max_students = current_app.config['EXPORT_MAX_STUDENTS']
    max_sessions = current_app.config['EXPORT_MAX_SESSIONS']
    max_cells = current_app.config['EXPORT_MAX_CELLS']
    raw_student_limit = _optional_int_arg('student_limit', 1)
    raw_student_offset = _optional_int_arg('student_offset', 0, 1_000_000)
    raw_session_limit = _optional_int_arg('session_limit', 1)
    raw_session_offset = _optional_int_arg('session_offset', 0, 1_000_000)

    too_large_msg = (
        f'Register export exceeds bounds (maximum {max_students} students, {max_sessions} sessions, '
        f'{max_cells} cells per request). Pass student_limit, student_offset, session_limit and '
        'session_offset query parameters to export in pages.'
    )
    if (
        (raw_student_limit is not None and raw_student_limit > max_students)
        or (raw_session_limit is not None and raw_session_limit > max_sessions)
        or (raw_student_limit is not None and raw_session_limit is not None
            and raw_student_limit * raw_session_limit > max_cells)
    ):
        raise ApiError(too_large_msg, 413, 'EXPORT_TOO_LARGE')

    student_sliced = raw_student_limit is not None or raw_student_offset is not None
    session_sliced = raw_session_limit is not None or raw_session_offset is not None
    eff_student_limit = raw_student_limit if raw_student_limit is not None else max_students
    eff_student_offset = raw_student_offset if raw_student_offset is not None else 0
    eff_session_limit = raw_session_limit if raw_session_limit is not None else max_sessions
    eff_session_offset = raw_session_offset if raw_session_offset is not None else 0

    limited('export', g.user['id'], current_app.config['EXPORT_RATE_LIMIT'])
    release_once = _acquire_export_slot()
    if release_once is None:
        return _export_busy_response()

    try:
        with read_snapshot() as db:
            offering = offering_access(identifier)
            clauses = ['s.offering_id=?']
            args = [identifier]
            if g.user['role'] == 'professor':
                clauses.append('(s.professor_id=? OR EXISTS(SELECT 1 FROM offering_instructors oi WHERE oi.offering_id=s.offering_id AND oi.user_id=?))')
                args.extend([g.user['id'], g.user['id']])
            scope = ' AND '.join(clauses)
            total_sessions = db.execute('SELECT count(*) FROM class_sessions s WHERE ' + scope, args).fetchone()[0]
            total_students = db.execute(
                'SELECT count(DISTINCT e.user_id) FROM enrolments e JOIN class_sessions s ON s.id=e.session_id WHERE ' + scope,
                args,
            ).fetchone()[0]
            if (not student_sliced and total_students > max_students) or (not session_sliced and total_sessions > max_sessions):
                raise ApiError(too_large_msg, 413, 'EXPORT_TOO_LARGE')
            slice_students = min(max(0, total_students - eff_student_offset), eff_student_limit)
            slice_sessions = min(max(0, total_sessions - eff_session_offset), eff_session_limit)
            if slice_students * slice_sessions > max_cells:
                raise ApiError(too_large_msg, 413, 'EXPORT_TOO_LARGE')

            sessions = list(db.execute(
                'SELECT s.id,s.title,s.held_on FROM class_sessions s WHERE ' + scope +
                ' ORDER BY CASE WHEN s.held_on IS NULL THEN 1 ELSE 0 END,s.held_on ASC,s.created_at ASC,s.id LIMIT ? OFFSET ?',
                [*args, eff_session_limit, eff_session_offset],
            ))
            users = list(db.execute(
                '''SELECT DISTINCT u.id,u.reference,u.name,p.code AS programme_code,p.level AS programme_level
                   FROM users u LEFT JOIN programmes p ON p.id=u.programme_id
                   JOIN enrolments e ON e.user_id=u.id
                   JOIN class_sessions s ON s.id=e.session_id WHERE ''' + scope +
                ' ORDER BY u.reference,u.id LIMIT ? OFFSET ?',
                [*args, eff_student_limit, eff_student_offset],
            ))
            grid = {}
            if sessions and users:
                stamp = now()
                session_ids = [s['id'] for s in sessions]
                for s_idx in range(0, len(session_ids), _REGISTER_SESSION_CHUNK):
                    s_chunk = session_ids[s_idx:s_idx + _REGISTER_SESSION_CHUNK]
                    s_in = 's.id IN (' + ','.join('?' for _ in s_chunk) + ')'
                    for u_idx in range(0, len(users), _REGISTER_STUDENT_CHUNK):
                        u_chunk = users[u_idx:u_idx + _REGISTER_STUDENT_CHUNK]
                        u_ids = [u['id'] for u in u_chunk]
                        where = [s_in, 'e.user_id IN (' + ','.join('?' for _ in u_ids) + ')']
                        for r in db.execute(record_query(where), [stamp, stamp, stamp, *s_chunk, *u_ids]):
                            grid[(r['user_id'], r['session_id'])] = dict(r)
        headers = ['reference', 'name', 'classes_enrolled', 'present', 'late_subset_of_present', 'reviewed_absent', 'pending_review', 'incomplete', 'programme']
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
            prog = f"{u['programme_level']} {u['programme_code']}" if u['programme_code'] else ''
            rows.append([u['reference'], u['name'], enrolled_count, present, late, absent, pending, incomplete, prog, *cells])
        safe_code = ''.join(ch for ch in f"{offering['code']}-{offering['section']}" if ch.isalnum() or ch in '-_')[:40]
        close_db()
        return _csv_response(f'register-{safe_code}.csv', headers, rows, on_close=release_once)
    except BaseException:
        release_once()
        raise


@bulk_api.get('/me/export')
@require_user()
def personal_data_export():
    """Self-service privacy export of the authenticated user's own stored metadata (no raw coordinates/keys)."""
    max_rows = current_app.config['EXPORT_MAX_ROWS']
    section = (request.args.get('section') or '').strip().lower()
    fmt = (request.args.get('format') or 'json').strip().lower()
    valid_sections = ('', 'all', 'profile', 'credentials', 'courses', 'sessions', 'attempts')
    if section not in valid_sections:
        raise ApiError('Invalid export section.')
    if fmt not in ('json', 'csv'):
        raise ApiError('Export format must be json or csv.')
    raw_limit = _optional_int_arg('limit', 1, max_rows)
    raw_offset = _optional_int_arg('offset', 0, 1_000_000)
    paginated = raw_limit is not None or raw_offset is not None
    eff_limit = raw_limit if raw_limit is not None else max_rows
    eff_offset = raw_offset if raw_offset is not None else 0
    effective_section = (section if section and section != 'all' else 'sessions') if fmt == 'csv' else (section or 'all')

    user_id = g.user['id']
    limited('export', user_id, current_app.config['EXPORT_RATE_LIMIT'])
    release_once = _acquire_export_slot()
    if release_once is None:
        return _export_busy_response()

    def _bound_rows(rows):
        if not paginated and len(rows) > max_rows:
            raise ApiError(
                f'Personal export exceeds maximum of {max_rows} rows per request. '
                'Pass section, limit and offset query parameters to export in pages.',
                413,
                'EXPORT_TOO_LARGE',
            )
        return rows[:eff_limit], page_info(rows, eff_limit, eff_offset)

    try:
        profile = None
        creds = None
        courses = None
        enrolments = None
        attempts = None
        section_pages = {}

        with read_snapshot() as db:
            stamp = now()
            if effective_section in ('all', 'profile'):
                profile = dict(db.execute(
                    '''SELECT u.id,u.reference,u.name,u.role,u.active,u.created_at,
                              u.programme_id,p.code AS programme_code,p.name AS programme_name,p.level AS programme_level
                       FROM users u LEFT JOIN programmes p ON p.id=u.programme_id WHERE u.id=?''',
                    (user_id,),
                ).fetchone())
                section_pages['profile'] = {'limit': eff_limit, 'offset': eff_offset, 'has_more': False, 'next_offset': None}
            if effective_section in ('all', 'credentials'):
                raw_creds = [dict(r) for r in db.execute(
                    '''SELECT id,label,backed_up,revoked,created_at,last_used_at,revoked_at
                       FROM credentials WHERE user_id=? ORDER BY created_at DESC LIMIT ? OFFSET ?''',
                    (user_id, eff_limit + 1, eff_offset),
                )]
                creds, section_pages['credentials'] = _bound_rows(raw_creds)
            if effective_section in ('all', 'courses'):
                raw_courses = [dict(r) for r in db.execute(
                    '''SELECT o.id AS offering_id,c.code,c.title,t.label AS semester,o.section,ce.active,ce.joined_at,ce.updated_at
                       FROM course_enrolments ce JOIN course_offerings o ON o.id=ce.offering_id
                       JOIN courses c ON c.id=o.course_id JOIN semesters t ON t.id=o.semester_id
                       WHERE ce.user_id=? ORDER BY t.starts_on DESC,c.code,o.id LIMIT ? OFFSET ?''',
                    (user_id, eff_limit + 1, eff_offset),
                )]
                courses, section_pages['courses'] = _bound_rows(raw_courses)
            if effective_section in ('all', 'sessions'):
                raw_enrolments = [dict(r) for r in db.execute(
                    '''SELECT s.id AS session_id,s.title,s.held_on,s.offering_id,s.cancelled,s.archived_at
                       FROM enrolments e JOIN class_sessions s ON s.id=e.session_id
                       WHERE e.user_id=? ORDER BY s.created_at DESC,s.id LIMIT ? OFFSET ?''',
                    (user_id, eff_limit + 1, eff_offset),
                )]
                enrolments, section_pages['sessions'] = _bound_rows(raw_enrolments)
                if enrolments:
                    att_map = assess_attendance_batch(db, [(user_id, s['session_id']) for s in enrolments], stamp=stamp)
                    session_ids = [s['session_id'] for s in enrolments]
                    reviews = {}
                    for idx in range(0, len(session_ids), 400):
                        chunk = session_ids[idx:idx + 400]
                        ph = ','.join('?' for _ in chunk)
                        for r in db.execute(
                            f'SELECT session_id,reason,open,created_at FROM review_requests WHERE user_id=? AND session_id IN ({ph})',
                            (user_id, *chunk),
                        ):
                            reviews[r['session_id']] = dict(r)
                    for item in enrolments:
                        item['attendance'], _ = att_map[(user_id, item['session_id'])]
                        item['review_request'] = reviews.get(item['session_id'])
            if effective_section in ('all', 'attempts'):
                raw_attempts = [dict(r) for r in db.execute(
                    '''SELECT id,session_id,stage,accepted_at,deadline,status,outcome,geofence_result,completed_at
                       FROM attempts WHERE user_id=? ORDER BY accepted_at DESC,id LIMIT ? OFFSET ?''',
                    (user_id, eff_limit + 1, eff_offset),
                )]
                attempts, section_pages['attempts'] = _bound_rows(raw_attempts)
            if effective_section == 'all' and not paginated:
                combined = len(creds) + len(courses) + len(enrolments) + len(attempts)
                if combined > max_rows:
                    raise ApiError(
                        f'Combined personal export exceeds maximum of {max_rows} rows per request. '
                        'Pass section, limit and offset query parameters to export in pages.',
                        413,
                        'EXPORT_TOO_LARGE',
                    )

        with transaction() as db:
            audit(db, user_id, PERSONAL_DATA_EXPORTED, user_id, {'section': effective_section, 'format': fmt}, stamp=stamp)

        ref_source = profile['reference'] if profile is not None else g.user['reference']
        safe_ref = ''.join(ch for ch in ref_source if ch.isalnum() or ch in '-_')[:32] or 'account'
        close_db()

        if fmt == 'csv':
            if effective_section == 'profile':
                prog = f"{profile['programme_level']} {profile['programme_code']}" if profile.get('programme_code') else ''
                return _csv_response(
                    f'{safe_ref}-profile.csv',
                    ['reference', 'name', 'role', 'programme', 'active', 'created_at'],
                    [[profile['reference'], profile['name'], profile['role'], prog, 'yes' if profile['active'] else 'no', profile['created_at']]],
                    on_close=release_once,
                )
            if effective_section == 'credentials':
                return _csv_response(
                    f'{safe_ref}-passkeys.csv',
                    ['id', 'label', 'type', 'status', 'created_at', 'last_used_at'],
                    [[c['id'][:16], c['label'], 'synced' if c['backed_up'] else 'device-bound',
                      'revoked' if c['revoked'] else 'active', c['created_at'], c['last_used_at'] or ''] for c in creds],
                    on_close=release_once,
                )
            if effective_section == 'courses':
                return _csv_response(
                    f'{safe_ref}-courses.csv',
                    ['semester', 'code', 'title', 'section', 'status', 'joined_at'],
                    [[c['semester'], c['code'], c['title'], c['section'], 'enrolled' if c['active'] else 'withdrawn', c['joined_at']] for c in courses],
                    on_close=release_once,
                )
            if effective_section == 'attempts':
                return _csv_response(
                    f'{safe_ref}-attempts.csv',
                    ['session_id', 'stage', 'status', 'outcome', 'geofence_result', 'accepted_at', 'completed_at'],
                    [[a['session_id'], a['stage'], a['status'], a['outcome'] or '', a['geofence_result'] or '',
                      a['accepted_at'], a['completed_at'] or ''] for a in attempts],
                    on_close=release_once,
                )
            return _csv_response(
                f'{safe_ref}-attendance.csv',
                ['held_on', 'title', 'checkpoints', 'state', 'timing', 'confirmed', 'review_reason'],
                [[s['held_on'] or '', s['title'], ' + '.join(s['attendance']['checkpoints']),
                  s['attendance']['state'] or 'INCOMPLETE', s['attendance']['timing'] or '',
                  'yes' if s['attendance']['confirmed'] else 'no',
                  (s['review_request']['reason'] if s.get('review_request') else '')] for s in enrolments],
                on_close=release_once,
            )

        privacy_note = 'Raw student coordinates and biometric data are never collected or stored by this application.'
        if effective_section == 'all':
            payload = {
                'exported_at': stamp,
                'privacy_note': privacy_note,
                'profile': profile,
                'credentials': creds,
                'course_enrolments': courses,
                'sessions': enrolments,
                'attempt_outcomes': attempts,
            }
            if paginated:
                any_more = any(section_pages[k]['has_more'] for k in ('credentials', 'courses', 'sessions', 'attempts'))
                payload['page'] = {
                    'limit': eff_limit,
                    'offset': eff_offset,
                    'has_more': any_more,
                    'next_offset': eff_offset + eff_limit if any_more else None,
                }
        else:
            data_map = {
                'profile': ('profile', profile),
                'credentials': ('credentials', creds),
                'courses': ('course_enrolments', courses),
                'sessions': ('sessions', enrolments),
                'attempts': ('attempt_outcomes', attempts),
            }
            key_name, value = data_map[effective_section]
            payload = {
                'exported_at': stamp,
                'section': effective_section,
                'privacy_note': privacy_note,
                key_name: value,
            }
            if paginated:
                payload['page'] = section_pages[effective_section]

        response = jsonify(payload)
        release_once()
        return response
    except BaseException:
        release_once()
        raise
