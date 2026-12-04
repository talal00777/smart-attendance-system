"""Semester, course and teaching-offering management."""
from datetime import date
import re
from flask import Blueprint, g, jsonify, request
from .audit_events import (
    ACADEMIC_ARCHIVE_ACTIONS,
    COURSE_CREATED,
    COURSE_ENROLLED,
    COURSE_UPDATED,
    COURSE_WITHDRAWN,
    OFFERING_CREATED,
    OFFERING_INSTRUCTOR_ADDED,
    OFFERING_INSTRUCTOR_REMOVED,
    OFFERING_PROFESSOR_CHANGED,
    OFFERING_UPDATED,
    PROGRAMME_CREATED,
    PROGRAMME_UPDATED,
    SEMESTER_CREATED,
    SEMESTER_UPDATED,
    SESSION_COURSE_ASSIGNED,
)
from .common import ApiError, audit, body, now, page_info, page_request, require_user, text, uid
from .db import get_db, read_snapshot, transaction, lock_resource

academics = Blueprint('academics', __name__, url_prefix='/api/v3')
PROGRAMME_LEVELS = ('Foundation', 'Diploma', 'BSc', 'BA', 'MSc', 'MA', 'PhD')
_LEVEL_LOOKUP = {lvl.lower(): lvl for lvl in PROGRAMME_LEVELS}
OFFERING_SELECT = '''SELECT o.*, c.code, c.title, c.archived_at AS course_archived_at,
 c.programme_id, p.code AS programme_code, p.name AS programme_name, p.level AS programme_level,
 p.archived_at AS programme_archived_at,
 t.label AS semester_label, t.starts_on, t.ends_on, t.archived_at AS semester_archived_at,
 u.name AS professor_name FROM course_offerings o JOIN courses c ON c.id=o.course_id
 LEFT JOIN programmes p ON p.id=c.programme_id
 JOIN semesters t ON t.id=o.semester_id JOIN users u ON u.id=o.professor_id'''


def valid_programme_level(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise ApiError('Choose a valid degree level: ' + ', '.join(PROGRAMME_LEVELS) + '.')
    canonical = _LEVEL_LOOKUP.get(raw.strip().lower())
    if canonical is None:
        raise ApiError('Choose a valid degree level: ' + ', '.join(PROGRAMME_LEVELS) + '.')
    return canonical


def valid_programme_code(raw):
    value = raw.strip().upper() if isinstance(raw, str) else ''
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9._-]{0,29}', value):
        raise ApiError('Programme code must contain letters, numbers, dots, underscores or hyphens (1-30 chars).')
    return value


def check_course_enrolment_rules(db, offering, student, *, allow_cross_programme=False, override_reason=None):
    """Enforce single active section per course+semester and strict Programme+Level matching."""
    lock_resource(db, 'course_enrol', f"{offering['course_id']}:{offering['semester_id']}:{student['id']}")
    conflict = db.execute('''SELECT o.id, o.section FROM course_enrolments ce
        JOIN course_offerings o ON o.id=ce.offering_id
        WHERE ce.user_id=? AND ce.active=1 AND o.course_id=? AND o.semester_id=? AND o.id!=?
        LIMIT 1''', (student['id'], offering['course_id'], offering['semester_id'], offering['id'])).fetchone()
    if conflict is not None:
        return (
            None,
            'SECTION_CONFLICT',
            f"Student is already actively enrolled in Section {conflict['section']} of this course for this semester. "
            f"Withdraw them from Section {conflict['section']} before enrolling in Section {offering['section']}.",
        )
    course_pid = offering['programme_id']
    student_pid = student['programme_id']
    if course_pid is not None and student_pid != course_pid:
        course_lbl = f"{offering['programme_level']} {offering['programme_code']}"
        if g.user['role'] == 'admin' and allow_cross_programme:
            if not isinstance(override_reason, str) or not override_reason.strip() or len(override_reason.strip()) > 300:
                return (None, 'OVERRIDE_REASON_REQUIRED', 'Administrator cross-programme override requires a reason (1-300 characters).')
            return (1, None, None)
        if student_pid is None:
            msg = (
                f"Student is not assigned to a programme yet, but this course belongs to {course_lbl}. "
                f"Assign the student to {course_lbl} first, or have an administrator approve a cross-programme override."
            )
        else:
            stu_prog = db.execute('SELECT code,level FROM programmes WHERE id=?', (student_pid,)).fetchone()
            stu_lbl = f"{stu_prog['level']} {stu_prog['code']}" if stu_prog else 'another programme'
            msg = (
                f"Student belongs to {stu_lbl}, but this course belongs to {course_lbl}. "
                "Only an administrator can approve a cross-programme elective override."
            )
        return (None, 'PROGRAMME_MISMATCH', msg)
    return (0, None, None)


def structure_lock(db, exclusive=False):
    if getattr(db, 'mode', None) == 'write':
        lock_resource(db, 'academic', 'structure', shared=not exclusive)


def visibility():
    if g.user['role'] == 'admin': return '1=1', []
    if g.user['role'] == 'professor':
        return '''(o.professor_id=? OR EXISTS(SELECT 1 FROM class_sessions hs WHERE hs.offering_id=o.id AND hs.professor_id=?)
          OR EXISTS(SELECT 1 FROM offering_instructors oi WHERE oi.offering_id=o.id AND oi.user_id=?))''', [g.user['id']]*3
    return '''(EXISTS(SELECT 1 FROM course_enrolments ce WHERE ce.offering_id=o.id AND ce.user_id=? AND ce.active=1) OR
      EXISTS(SELECT 1 FROM class_sessions hs JOIN enrolments he ON he.session_id=hs.id WHERE hs.offering_id=o.id AND he.user_id=?))''', [g.user['id']]*2


def _instructor_role(db, row):
    if g.user['role'] == 'admin':
        return 'admin'
    if g.user['role'] != 'professor':
        return None
    if row['professor_id'] == g.user['id']:
        return 'owner'
    assigned = db.execute('SELECT role FROM offering_instructors WHERE offering_id=? AND user_id=?',
                          (row['id'], g.user['id'])).fetchone()
    return assigned['role'] if assigned else None


def offering_access(identifier, manage=False, writable=False, lock_offering=False, owner_only=False):
    db = get_db()
    structure_lock(db)
    if lock_offering and getattr(db, 'mode', None) == 'write':
        lock_resource(db, 'offering', identifier)
    clause, args = visibility()
    row = db.execute(OFFERING_SELECT + ' WHERE o.id=? AND ' + clause, [identifier, *args]).fetchone()
    if row is None:
        raise ApiError('Course offering not found or not assigned to you.', 404, 'NOT_FOUND')
    role = _instructor_role(db, row)
    if owner_only and role not in ('admin', 'owner'):
        raise ApiError('Only the assigned professor or an administrator can perform this action.', 403, 'FORBIDDEN')
    if manage and role not in ('admin', 'owner', 'co_instructor'):
        raise ApiError('You cannot manage this course offering.', 403, 'FORBIDDEN')
    if writable:
        require_open(row)
    return row


def require_open(row):
    if any(row[key] is not None for key in ('archived_at', 'course_archived_at', 'semester_archived_at', 'programme_archived_at')):
        raise ApiError('Restore the programme, semester, course and offering before adding activity.', 409, 'COURSE_ARCHIVED')


def session_course_open(session):
    if session['offering_id']:
        require_open(get_db().execute(OFFERING_SELECT + ' WHERE o.id=?', (session['offering_id'],)).fetchone())


def iso_date(data, key):
    value = text(data, key, 10)
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ApiError(f'{key} must be a valid YYYY-MM-DD date.')
    if parsed.isoformat() != value:
        raise ApiError(f'{key} must use YYYY-MM-DD.')
    return value


def active_professor(db, identifier):
    if not db.execute("SELECT 1 FROM users WHERE id=? AND role='professor' AND active=1", (identifier,)).fetchone():
        raise ApiError('Assign an active professor.')


def valid_zone_key(raw):
    value = raw.strip().lower() if isinstance(raw, str) else ''
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,40}', value):
        raise ApiError('Boundary zone key must use lowercase letters, digits, hyphens or underscores.')
    return value


def offering_json(row):
    item = dict(row)
    role = _instructor_role(get_db(), row)
    item['instructor_role'] = role
    item['can_manage'] = role in ('admin', 'owner', 'co_instructor')
    item['can_administer'] = role in ('admin', 'owner')
    item['archived'] = any(row[key] is not None for key in ('archived_at', 'course_archived_at', 'semester_archived_at', 'programme_archived_at'))
    return item


@academics.get('/programmes')
@require_user()
def programmes():
    limit, offset, _, pattern = page_request()
    scope = request.args.get('scope', 'all')
    if scope not in ('active', 'archived', 'all'):
        raise ApiError('Choose active, archived or all programmes.')
    clauses = ["(LOWER(p.code) LIKE ? ESCAPE '\\' OR LOWER(p.name) LIKE ? ESCAPE '\\' OR LOWER(p.level) LIKE ? ESCAPE '\\')"]
    params = [pattern, pattern, pattern]
    raw_level = request.args.get('level')
    if raw_level:
        clauses.append('p.level=?')
        params.append(valid_programme_level(raw_level))
    if scope != 'all':
        clauses.append('p.archived_at IS NULL' if scope == 'active' else 'p.archived_at IS NOT NULL')
    if g.user['role'] != 'admin':
        clause, args = visibility()
        clauses.append(
            '(EXISTS(SELECT 1 FROM courses c JOIN course_offerings o ON o.course_id=c.id WHERE c.programme_id=p.id AND '
            + clause + ') OR EXISTS(SELECT 1 FROM users u WHERE u.id=? AND u.programme_id=p.id))'
        )
        params.extend([*args, g.user['id']])
    with read_snapshot() as db:
        rows = list(db.execute(
            'SELECT p.* FROM programmes p WHERE ' + ' AND '.join(clauses) + ' ORDER BY p.level,p.code,p.id LIMIT ? OFFSET ?',
            [*params, limit + 1, offset],
        ))
    return jsonify({'programmes': [dict(r) for r in rows[:limit]], 'levels': list(PROGRAMME_LEVELS), 'page': page_info(rows, limit, offset)})


@academics.post('/programmes')
@require_user('admin')
def create_programme():
    data = body()
    code = valid_programme_code(data.get('code'))
    name = text(data, 'name')
    level = valid_programme_level(data.get('level'))
    identifier = uid()
    with transaction() as db:
        structure_lock(db, False)
        stamp = now()
        db.execute(
            'INSERT INTO programmes(id,code,name,level,archived_at,created_by,created_at) VALUES(?,?,?,?,NULL,?,?)',
            (identifier, code, name, level, g.user['id'], stamp),
        )
        audit(db, g.user['id'], PROGRAMME_CREATED, identifier, {'code': code, 'name': name, 'level': level}, stamp=stamp)
    return jsonify({'id': identifier, 'code': code, 'name': name, 'level': level}), 201


@academics.post('/programmes/<identifier>/edit')
@require_user('admin')
def edit_programme(identifier):
    data = body()
    has_code = 'code' in data and data.get('code') not in (None, '')
    has_name = 'name' in data and data.get('name') not in (None, '')
    has_level = 'level' in data and data.get('level') not in (None, '')
    if not (has_code or has_name or has_level):
        raise ApiError('Provide code, name or level to update.')
    with transaction() as db:
        structure_lock(db, True)
        old = db.execute('SELECT * FROM programmes WHERE id=?', (identifier,)).fetchone()
        if old is None:
            raise ApiError('Programme not found.', 404, 'NOT_FOUND')
        new_code = valid_programme_code(data['code']) if has_code else old['code']
        new_name = text(data, 'name') if has_name else old['name']
        new_level = valid_programme_level(data['level']) if has_level else old['level']
        stamp = now()
        db.execute('UPDATE programmes SET code=?,name=?,level=? WHERE id=?', (new_code, new_name, new_level, identifier))
        audit(
            db, g.user['id'], PROGRAMME_UPDATED, identifier,
            {'previous': {'code': old['code'], 'name': old['name'], 'level': old['level']},
             'new': {'code': new_code, 'name': new_name, 'level': new_level}},
            stamp=stamp,
        )
    return jsonify({'ok': True})


@academics.get('/semesters')
@require_user()
def semesters():
    limit, offset, _, pattern = page_request()
    clause, args = visibility()
    where = "LOWER(t.label) LIKE ? ESCAPE '\\'"
    params = [pattern]
    if g.user['role'] != 'admin':
        where += ' AND EXISTS(SELECT 1 FROM course_offerings o WHERE o.semester_id=t.id AND ' + clause + ')'
        params += args
    with read_snapshot() as db:
        rows = list(db.execute('SELECT t.* FROM semesters t WHERE ' + where + ' ORDER BY t.starts_on DESC,t.id LIMIT ? OFFSET ?', [*params, limit+1, offset]))
    return jsonify({'semesters': [dict(r) for r in rows[:limit]], 'page': page_info(rows, limit, offset)})


@academics.post('/semesters')
@require_user('admin')
def create_semester():
    data = body()
    label = text(data, 'label')
    start = iso_date(data, 'starts_on')
    end = iso_date(data, 'ends_on')
    identifier = uid()
    if end < start:
        raise ApiError('Semester end must be on or after its start.')
    with transaction() as db:
        structure_lock(db, False)
        stamp = now()
        db.execute('INSERT INTO semesters(id,label,starts_on,ends_on,archived_at,created_by,created_at) VALUES(?,?,?,?,NULL,?,?)',
                   (identifier, label, start, end, g.user['id'], stamp))
        audit(db, g.user['id'], SEMESTER_CREATED, identifier, stamp=stamp)
    return jsonify({'id': identifier}), 201


@academics.post('/semesters/<identifier>/edit')
@require_user('admin')
def edit_semester(identifier):
    data = body()
    label = text(data, 'label')
    start = iso_date(data, 'starts_on')
    end = iso_date(data, 'ends_on')
    if end < start:
        raise ApiError('Semester end must be on or after its start.')
    with transaction() as db:
        structure_lock(db, True)
        old = db.execute('SELECT * FROM semesters WHERE id=?', (identifier,)).fetchone()
        if old is None:
            raise ApiError('Semester not found.', 404, 'NOT_FOUND')
        out_of_range = db.execute('''SELECT 1 FROM class_sessions s JOIN course_offerings o ON o.id=s.offering_id
            WHERE o.semester_id=? AND s.held_on IS NOT NULL AND (s.held_on<? OR s.held_on>?) LIMIT 1''',
            (identifier, start, end)).fetchone()
        if out_of_range:
            raise ApiError('Existing class dates fall outside the updated semester range.', 409)
        stamp = now()
        db.execute('UPDATE semesters SET label=?,starts_on=?,ends_on=? WHERE id=?', (label, start, end, identifier))
        audit(db, g.user['id'], SEMESTER_UPDATED, identifier,
              {'previous': {'label': old['label'], 'starts_on': old['starts_on'], 'ends_on': old['ends_on']},
               'new': {'label': label, 'starts_on': start, 'ends_on': end}}, stamp=stamp)
    return jsonify({'ok': True})


@academics.get('/courses')
@require_user('admin')
def courses():
    limit, offset, _, pattern = page_request()
    clauses = ["(LOWER(c.code) LIKE ? ESCAPE '\\' OR LOWER(c.title) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(p.code,'')) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(p.name,'')) LIKE ? ESCAPE '\\')"]
    params = [pattern, pattern, pattern, pattern]
    prog_id = request.args.get('programme_id')
    if prog_id == 'unassigned':
        clauses.append('c.programme_id IS NULL')
    elif prog_id:
        clauses.append('c.programme_id=?')
        params.append(prog_id)
    raw_level = request.args.get('level')
    if raw_level:
        clauses.append('p.level=?')
        params.append(valid_programme_level(raw_level))
    with read_snapshot() as db:
        rows = list(db.execute(
            '''SELECT c.*, p.code AS programme_code, p.name AS programme_name, p.level AS programme_level,
                      p.archived_at AS programme_archived_at
               FROM courses c LEFT JOIN programmes p ON p.id=c.programme_id
               WHERE ''' + ' AND '.join(clauses) + ' ORDER BY c.code,c.id LIMIT ? OFFSET ?',
            (*params, limit + 1, offset),
        ))
    return jsonify({'courses': [dict(r) for r in rows[:limit]], 'page': page_info(rows, limit, offset)})


@academics.post('/courses')
@require_user('admin')
def create_course():
    data = body()
    code = text(data, 'code', 30).upper()
    title = text(data, 'title')
    raw_pid = data.get('programme_id')
    if isinstance(raw_pid, str):
        programme_id = raw_pid.strip() or None
    elif raw_pid is None:
        programme_id = None
    else:
        raise ApiError('programme_id must be text.')
    identifier = uid()
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9._-]{0,29}', code):
        raise ApiError('Course code must contain letters, numbers, dots, underscores or hyphens.')
    with transaction() as db:
        structure_lock(db, False)
        if programme_id is not None:
            if db.execute('SELECT 1 FROM programmes WHERE id=? AND archived_at IS NULL', (programme_id,)).fetchone() is None:
                raise ApiError('Select an active programme.')
        stamp = now()
        db.execute(
            'INSERT INTO courses(id,code,title,archived_at,created_by,created_at,programme_id) VALUES(?,?,?,NULL,?,?,?)',
            (identifier, code, title, g.user['id'], stamp, programme_id),
        )
        details = {'programme_id': programme_id} if programme_id is not None else {}
        audit(db, g.user['id'], COURSE_CREATED, identifier, details, stamp=stamp)
    return jsonify({'id': identifier}), 201


@academics.post('/courses/<identifier>/edit')
@require_user('admin')
def edit_course(identifier):
    data = body()
    has_title = 'title' in data and data.get('title') not in (None, '')
    has_programme = 'programme_id' in data
    if not has_title and not has_programme:
        raise ApiError('Provide title or programme_id to update.')
    new_pid = None
    if has_programme:
        raw_pid = data.get('programme_id')
        if isinstance(raw_pid, str):
            new_pid = raw_pid.strip() or None
        elif raw_pid is not None:
            raise ApiError('programme_id must be text or null.')
    with transaction() as db:
        structure_lock(db, True if has_programme else False)
        old = db.execute('SELECT * FROM courses WHERE id=?', (identifier,)).fetchone()
        if old is None:
            raise ApiError('Course not found.', 404, 'NOT_FOUND')
        final_title = text(data, 'title') if has_title else old['title']
        final_pid = new_pid if has_programme else old['programme_id']
        if has_programme and final_pid is not None:
            if db.execute('SELECT 1 FROM programmes WHERE id=? AND archived_at IS NULL', (final_pid,)).fetchone() is None:
                raise ApiError('Select an active programme.')
        stamp = now()
        db.execute('UPDATE courses SET title=?,programme_id=? WHERE id=?', (final_title, final_pid, identifier))
        audit(db, g.user['id'], COURSE_UPDATED, identifier,
              {'previous_title': old['title'], 'title': final_title,
               'previous_programme_id': old['programme_id'], 'programme_id': final_pid}, stamp=stamp)
    return jsonify({'ok': True})


@academics.get('/offerings')
@require_user()
def offerings():
    limit, offset, _, pattern = page_request()
    clause, args = visibility()
    clauses = [
        clause,
        "(LOWER(c.code) LIKE ? ESCAPE '\\' OR LOWER(c.title) LIKE ? ESCAPE '\\' OR LOWER(o.section) LIKE ? ESCAPE '\\' "
        "OR LOWER(COALESCE(p.code,'')) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(p.name,'')) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(p.level,'')) LIKE ? ESCAPE '\\')",
    ]
    args += [pattern] * 6
    if request.args.get('semester_id'):
        clauses.append('o.semester_id=?')
        args.append(request.args['semester_id'])
    prog_id = request.args.get('programme_id')
    if prog_id == 'unassigned':
        clauses.append('c.programme_id IS NULL')
    elif prog_id:
        clauses.append('c.programme_id=?')
        args.append(prog_id)
    raw_level = request.args.get('level')
    if raw_level:
        clauses.append('p.level=?')
        args.append(valid_programme_level(raw_level))
    scope = request.args.get('scope', 'active')
    if scope not in ('active', 'archived', 'all'):
        raise ApiError('Choose active, archived or all courses.')
    archived = '(o.archived_at IS NOT NULL OR c.archived_at IS NOT NULL OR t.archived_at IS NOT NULL OR p.archived_at IS NOT NULL)'
    if scope != 'all':
        clauses.append(archived if scope == 'archived' else 'NOT ' + archived)
    with read_snapshot() as db:
        rows = list(db.execute(OFFERING_SELECT + ' WHERE ' + ' AND '.join(clauses) + ' ORDER BY t.starts_on DESC,c.code,o.section,o.id LIMIT ? OFFSET ?', [*args, limit+1, offset]))
        counts = summaries([r['id'] for r in rows[:limit]])
        items = [dict(offering_json(r), summary=counts[r['id']]) for r in rows[:limit]]
    return jsonify({'offerings': items, 'page': page_info(rows, limit, offset)})


@academics.post('/offerings')
@require_user('admin')
def create_offering():
    data = body()
    identifier = uid()
    course_id = text(data, 'course_id')
    semester_id = text(data, 'semester_id')
    section = text(data, 'section', 40).upper()
    professor = text(data, 'professor_id')
    zone = valid_zone_key(data.get('boundary_zone', 'campus'))
    with transaction() as db:
        structure_lock(db, False)
        active_professor(db, professor)
        for table, value in (('courses', course_id), ('semesters', semester_id)):
            if not db.execute(f'SELECT 1 FROM {table} WHERE id=? AND archived_at IS NULL', (value,)).fetchone():
                raise ApiError('Select an active course and semester.')
        course_row = db.execute('SELECT programme_id FROM courses WHERE id=?', (course_id,)).fetchone()
        if course_row and course_row['programme_id'] is not None:
            if db.execute('SELECT 1 FROM programmes WHERE id=? AND archived_at IS NULL', (course_row['programme_id'],)).fetchone() is None:
                raise ApiError('Restore the course programme before creating a new offering.', 409, 'COURSE_ARCHIVED')
        stamp = now()
        db.execute('INSERT INTO course_offerings(id,course_id,semester_id,section,professor_id,archived_at,created_at,boundary_zone) VALUES(?,?,?,?,?,NULL,?,?)',
                   (identifier, course_id, semester_id, section, professor, stamp, zone))
        audit(db, g.user['id'], OFFERING_CREATED, identifier, {'boundary_zone': zone}, stamp=stamp)
    return jsonify({'id': identifier}), 201


@academics.post('/offerings/<identifier>/edit')
@require_user('admin', 'professor')
def edit_offering(identifier):
    data = body()
    section = text(data, 'section', 40).upper() if 'section' in data else None
    zone = valid_zone_key(data['boundary_zone']) if 'boundary_zone' in data else None
    if section is None and zone is None:
        raise ApiError('Provide section or boundary_zone to update.')
    with transaction() as db:
        row = offering_access(identifier, writable=True, lock_offering=True, owner_only=True)
        new_section = section if section is not None else row['section']
        new_zone = zone if zone is not None else row['boundary_zone']
        if zone is not None and zone != 'campus':
            if db.execute('SELECT 1 FROM boundaries WHERE zone_key=? AND active=1 LIMIT 1', (zone,)).fetchone() is None:
                raise ApiError('Selected boundary zone does not exist.', 400)
        stamp = now()
        db.execute('UPDATE course_offerings SET section=?,boundary_zone=? WHERE id=?', (new_section, new_zone, identifier))
        audit(db, g.user['id'], OFFERING_UPDATED, identifier,
              {'section': new_section, 'boundary_zone': new_zone}, stamp=stamp)
    return jsonify({'ok': True})


@academics.get('/offerings/<identifier>')
@require_user()
def offering(identifier):
    with read_snapshot() as db:
        item = offering_json(offering_access(identifier))
        item['summary'] = summary(identifier)
        if item['can_manage'] or item['instructor_role'] == 'ta':
            item['active_students'] = db.execute(
                'SELECT count(*) FROM course_enrolments ce JOIN users u ON u.id=ce.user_id WHERE ce.offering_id=? AND ce.active=1 AND u.active=1',
                (identifier,)).fetchone()[0]
        return jsonify({'offering': item})


def record_query(clauses):
    return '''     SELECT s.offering_id, s.id AS session_id, e.user_id,
     COALESCE(st.stage, ipst.stage) AS start_stage, COALESCE(en.stage, ipen.stage) AS end_stage,
     CASE WHEN rr.open=1 THEN 1 ELSE 0 END AS open_review, CASE WHEN a.locked=1 THEN a.state
      WHEN rr.open=1
       OR (s.cancelled=1 AND (COALESCE(st.stage, ipst.stage) IS NOT NULL OR COALESCE(en.stage, ipen.stage) IS NOT NULL))
       OR EXISTS(SELECT 1 FROM attempts f WHERE f.session_id=s.id AND f.user_id=e.user_id
         AND (f.review_required=1 OR (f.status='OPEN' AND f.deadline<=?))
         AND NOT EXISTS(SELECT 1 FROM checkpoints k WHERE k.user_id=f.user_id AND k.session_id=f.session_id AND k.stage=f.stage)
         AND NOT EXISTS(SELECT 1 FROM in_person_verifications ipk WHERE ipk.user_id=f.user_id AND ipk.session_id=f.session_id AND ipk.stage=f.stage)) THEN 'PENDING_REVIEW'
      WHEN COALESCE(en.stage, ipen.stage) IS NOT NULL AND (COALESCE(st.stage, ipst.stage) IS NOT NULL OR (
        NOT EXISTS(SELECT 1 FROM windows w WHERE w.session_id=s.id AND w.stage='START' AND w.cancelled=0 AND w.closed_at IS NULL AND w.closes_at>?)
        AND NOT EXISTS(SELECT 1 FROM attempts p JOIN windows pw ON pw.id=p.window_id WHERE p.session_id=s.id AND p.user_id=e.user_id AND p.stage='START' AND p.status='OPEN' AND p.deadline>? AND pw.cancelled=0))) THEN 'PRESENT'
      ELSE NULL END AS result,
     CASE WHEN a.locked=1 THEN a.timing WHEN COALESCE(st.stage, ipst.stage) IS NOT NULL THEN 'ON_TIME' ELSE 'LATE' END AS timing
     FROM class_sessions s JOIN enrolments e ON e.session_id=s.id
     LEFT JOIN attendance a ON a.session_id=s.id AND a.user_id=e.user_id
     LEFT JOIN review_requests rr ON rr.session_id=s.id AND rr.user_id=e.user_id
     LEFT JOIN checkpoints st ON st.session_id=s.id AND st.user_id=e.user_id AND st.stage='START'
     LEFT JOIN checkpoints en ON en.session_id=s.id AND en.user_id=e.user_id AND en.stage='END'
     LEFT JOIN in_person_verifications ipst ON ipst.session_id=s.id AND ipst.user_id=e.user_id AND ipst.stage='START'
     LEFT JOIN in_person_verifications ipen ON ipen.session_id=s.id AND ipen.user_id=e.user_id AND ipen.stage='END'
     WHERE ''' + ' AND '.join(clauses)


def summary(identifier):
    return summaries([identifier])[identifier]


def summaries(identifiers):
    if not identifiers:
        return {}
    placeholders = ','.join('?' for _ in identifiers)
    # Derive unresolved results without writing attendance from a dashboard read.
    clauses = [f's.offering_id IN ({placeholders})']
    args = list(identifiers)
    if g.user['role'] == 'student':
        clauses.append('e.user_id=?'); args.append(g.user['id'])
    elif g.user['role'] == 'professor':
        clauses.append('(s.professor_id=? OR EXISTS(SELECT 1 FROM offering_instructors oi WHERE oi.offering_id=s.offering_id AND oi.user_id=?))')
        args.extend([g.user['id'], g.user['id']])
    stamp = now()
    sql = 'WITH records AS (' + record_query(clauses) + ''') SELECT offering_id,count(*) AS records,COALESCE(SUM(open_review),0) AS open_reviews,
     COALESCE(SUM(CASE WHEN result='PRESENT' THEN 1 ELSE 0 END),0) AS present,
     COALESCE(SUM(CASE WHEN result='PRESENT' AND timing='LATE' THEN 1 ELSE 0 END),0) AS late,
     COALESCE(SUM(CASE WHEN result='ABSENT' THEN 1 ELSE 0 END),0) AS absent,
     COALESCE(SUM(CASE WHEN result='PENDING_REVIEW' THEN 1 ELSE 0 END),0) AS pending,
     COALESCE(SUM(CASE WHEN result IS NULL THEN 1 ELSE 0 END),0) AS incomplete FROM records GROUP BY offering_id'''
    result = {identifier: dict.fromkeys(('records', 'present', 'late', 'absent', 'pending', 'incomplete', 'sessions', 'open_reviews'), 0) for identifier in identifiers}
    for row in get_db().execute(sql, [stamp, stamp, stamp, *args]):
        values = dict(row); result[values.pop('offering_id')].update(values)
    sc = [f's.offering_id IN ({placeholders})']; sp = list(identifiers)
    if g.user['role'] == 'student':
        sc.append('EXISTS(SELECT 1 FROM enrolments e WHERE e.session_id=s.id AND e.user_id=?)'); sp.append(g.user['id'])
    elif g.user['role'] == 'professor':
        sc.append('(s.professor_id=? OR EXISTS(SELECT 1 FROM offering_instructors oi WHERE oi.offering_id=s.offering_id AND oi.user_id=?))')
        sp.extend([g.user['id'], g.user['id']])
    for row in get_db().execute('SELECT s.offering_id,count(*) AS count FROM class_sessions s WHERE ' + ' AND '.join(sc) + ' GROUP BY s.offering_id', sp):
        result[row['offering_id']]['sessions'] = row['count']
    return result


@academics.get('/offerings/<identifier>/instructors')
@require_user('admin', 'professor')
def list_instructors(identifier):
    with read_snapshot() as db:
        offering_access(identifier)
        rows = db.execute('''SELECT u.id,u.reference,u.name,u.active AS account_active,oi.role,oi.created_at
            FROM offering_instructors oi JOIN users u ON u.id=oi.user_id
            WHERE oi.offering_id=? ORDER BY oi.role,u.name,u.id''', (identifier,)).fetchall()
    return jsonify({'instructors': [dict(r) for r in rows]})


@academics.post('/offerings/<identifier>/instructors')
@require_user('admin', 'professor')
def manage_instructor(identifier):
    data = body()
    reference = text(data, 'reference')
    active = data.get('active', True)
    if type(active) is not bool:
        raise ApiError('active must be a boolean.')
    role = data.get('role', 'ta')
    if active and role not in ('co_instructor', 'ta'):
        raise ApiError('Choose co_instructor or ta.')
    lookup = get_db().execute("SELECT id FROM users WHERE reference=? AND role='professor'", (reference,)).fetchone()
    extra = [lookup['id']] if lookup else []
    with transaction(extra_users=extra) as db:
        row = offering_access(identifier, writable=True, lock_offering=True, owner_only=True)
        staff = db.execute("SELECT * FROM users WHERE reference=? AND role='professor'", (reference,)).fetchone()
        if staff is None or (active and not staff['active']):
            raise ApiError('Active professor reference not found.', 404)
        if staff['id'] == row['professor_id']:
            raise ApiError('This professor is already the primary owner of the offering.', 409)
        stamp = now()
        if active:
            db.execute('''INSERT INTO offering_instructors(offering_id,user_id,role,added_by,created_at) VALUES(?,?,?,?,?)
                ON CONFLICT(offering_id,user_id) DO UPDATE SET role=excluded.role,added_by=excluded.added_by''',
                (identifier, staff['id'], role, g.user['id'], stamp))
            audit(db, g.user['id'], OFFERING_INSTRUCTOR_ADDED, identifier, {'user_id': staff['id'], 'role': role}, stamp=stamp)
        else:
            deleted = db.execute('DELETE FROM offering_instructors WHERE offering_id=? AND user_id=?', (identifier, staff['id']))
            if deleted.rowcount == 0:
                raise ApiError('Professor is not assigned as a co-instructor or TA for this course.', 404)
            audit(db, g.user['id'], OFFERING_INSTRUCTOR_REMOVED, identifier, {'user_id': staff['id']}, stamp=stamp)
    return jsonify({'ok': True})


@academics.get('/offerings/<identifier>/roster')
@require_user('admin', 'professor')
def roster(identifier):
    limit, offset, _, pattern = page_request()
    with read_snapshot() as db:
        row = offering_access(identifier)
        if _instructor_role(db, row) not in ('admin', 'owner', 'co_instructor', 'ta'):
            raise ApiError('You cannot view this course roster.', 403, 'FORBIDDEN')
        rows = list(db.execute('''SELECT u.id,u.reference,u.name,u.active AS account_active,
          u.programme_id, p.code AS programme_code, p.name AS programme_name, p.level AS programme_level,
          ce.active, ce.cross_programme, ce.joined_at
         FROM course_enrolments ce JOIN users u ON u.id=ce.user_id
         LEFT JOIN programmes p ON p.id=u.programme_id
         WHERE ce.offering_id=?
          AND (LOWER(u.name) LIKE ? ESCAPE '\\' OR LOWER(u.reference) LIKE ? ESCAPE '\\')
         ORDER BY u.reference,u.id LIMIT ? OFFSET ?''', (identifier, pattern, pattern, limit+1, offset)))
    items = []
    for r in rows[:limit]:
        item = dict(r)
        item['cross_programme'] = bool(item['cross_programme'])
        items.append(item)
    return jsonify({'students': items, 'page': page_info(rows, limit, offset)})


@academics.get('/offerings/<identifier>/eligible-students')
@require_user('admin', 'professor')
def eligible_students(identifier):
    """Return active students scoped to this offering's Programme+Level who are not yet enrolled in any section of this course+semester."""
    limit, offset, _, pattern = page_request(default=50)
    include_other = request.args.get('include_other_programmes') == '1' and g.user['role'] == 'admin'
    filter_prog = request.args.get('programme_id')
    filter_level = request.args.get('level')
    with read_snapshot() as db:
        row = offering_access(identifier, manage=True)
        clauses = [
            "u.role='student'",
            'u.active=1',
            "(LOWER(u.name) LIKE ? ESCAPE '\\' OR LOWER(u.reference) LIKE ? ESCAPE '\\')",
            '''NOT EXISTS(
                SELECT 1 FROM course_enrolments ce JOIN course_offerings co ON co.id=ce.offering_id
                WHERE ce.user_id=u.id AND ce.active=1 AND co.course_id=? AND co.semester_id=?
            )''',
        ]
        params = [pattern, pattern, row['course_id'], row['semester_id']]
        if row['programme_id'] is not None and not include_other:
            clauses.append('u.programme_id=?')
            params.append(row['programme_id'])
        elif row['programme_id'] is None and g.user['role'] != 'admin':
            clauses.append('u.programme_id IS NULL')
        if g.user['role'] == 'admin' and (include_other or row['programme_id'] is None):
            if filter_prog == 'unassigned':
                clauses.append('u.programme_id IS NULL')
            elif filter_prog:
                clauses.append('u.programme_id=?')
                params.append(filter_prog)
            if filter_level:
                clauses.append('p.level=?')
                params.append(valid_programme_level(filter_level))
        rows = list(db.execute(
            '''SELECT u.id,u.reference,u.name,u.programme_id,
                      p.code AS programme_code,p.name AS programme_name,p.level AS programme_level
               FROM users u LEFT JOIN programmes p ON p.id=u.programme_id
               WHERE ''' + ' AND '.join(clauses) + ' ORDER BY u.reference,u.id LIMIT ? OFFSET ?',
            (*params, limit + 1, offset),
        ))
    return jsonify({
        'students': [dict(r) for r in rows[:limit]],
        'offering_programme_id': row['programme_id'],
        'offering_programme_code': row['programme_code'],
        'offering_programme_level': row['programme_level'],
        'page': page_info(rows, limit, offset),
    })


@academics.post('/offerings/<identifier>/enrol')
@require_user('admin', 'professor')
def enrol_course(identifier):
    data = body()
    reference = text(data, 'reference')
    active = data.get('active', True)
    if type(active) is not bool:
        raise ApiError('active must be a boolean.')
    allow_cross = data.get('allow_cross_programme', False)
    if type(allow_cross) is not bool:
        raise ApiError('allow_cross_programme must be a boolean.')
    override_reason = data.get('override_reason')
    if allow_cross and g.user['role'] != 'admin':
        raise ApiError('Only an administrator can approve a cross-programme elective override.', 403, 'FORBIDDEN')
    lookup = get_db().execute("SELECT id FROM users WHERE reference=? AND role='student'", (reference,)).fetchone()
    extra = [lookup['id']] if lookup else []
    with transaction(extra_users=extra) as db:
        row = offering_access(identifier, manage=True, writable=True, lock_offering=True)
        student = db.execute("SELECT * FROM users WHERE reference=? AND role='student'", (reference,)).fetchone()
        if student is None or (active and not student['active']):
            raise ApiError('Active student reference not found.', 404)
        cross_programme = 0
        if not active:
            existing = db.execute('SELECT 1 FROM course_enrolments WHERE offering_id=? AND user_id=?', (identifier, student['id'])).fetchone()
            if existing is None:
                raise ApiError('Student is not enrolled in this course.', 404)
        else:
            cross_programme, err_code, err_msg = check_course_enrolment_rules(
                db, row, student, allow_cross_programme=allow_cross, override_reason=override_reason,
            )
            if err_code is not None:
                status = 400 if err_code == 'OVERRIDE_REASON_REQUIRED' else 409
                raise ApiError(err_msg, status, err_code)
        stamp = now()
        if active:
            db.execute('''INSERT INTO course_enrolments(offering_id,user_id,active,joined_at,updated_at,cross_programme) VALUES(?,?,1,?,?,?)
              ON CONFLICT(offering_id,user_id) DO UPDATE SET active=1,updated_at=excluded.updated_at,cross_programme=excluded.cross_programme''',
              (identifier, student['id'], stamp, stamp, cross_programme))
        else:
            db.execute('UPDATE course_enrolments SET active=0,updated_at=? WHERE offering_id=? AND user_id=?',
                       (stamp, identifier, student['id']))
        details = {'student_id': student['id']}
        if active and cross_programme:
            details['cross_programme'] = True
            details['override_reason'] = override_reason.strip()
            details['student_programme_id'] = student['programme_id']
            details['course_programme_id'] = row['programme_id']
        audit(db, g.user['id'], COURSE_ENROLLED if active else COURSE_WITHDRAWN, identifier, details, stamp=stamp)
    return jsonify({'ok': True, 'cross_programme': bool(cross_programme)})


@academics.post('/offerings/<identifier>/professor')
@require_user('admin')
def assign_professor(identifier):
    professor = text(body(), 'professor_id')
    with transaction(extra_users=[professor]) as db:
        row = offering_access(identifier, writable=True, lock_offering=True, owner_only=True)
        active_professor(db, professor)
        stamp = now()
        db.execute('DELETE FROM offering_instructors WHERE offering_id=? AND user_id=?', (identifier, professor))
        db.execute('UPDATE course_offerings SET professor_id=? WHERE id=?', (professor, identifier))
        audit(db, g.user['id'], OFFERING_PROFESSOR_CHANGED, identifier,
              {'previous': row['professor_id'], 'professor_id': professor}, stamp=stamp)
    return jsonify({'ok': True})


@academics.post('/<kind>/<identifier>/archive')
@require_user('admin', 'professor')
def archive_academic(kind, identifier):
    if kind not in ('programmes', 'semesters', 'courses', 'offerings'):
        raise ApiError('Unknown record.', 404)
    archived = body().get('archived')
    if type(archived) is not bool:
        raise ApiError('archived must be a boolean.')
    if kind != 'offerings' and g.user['role'] != 'admin':
        raise ApiError('Administrator access required.', 403, 'FORBIDDEN')
    table = 'course_offerings' if kind == 'offerings' else kind
    with transaction() as db:
        structure_lock(db, True)
        row = offering_access(identifier, owner_only=True) if kind == 'offerings' else db.execute(f'SELECT * FROM {table} WHERE id=?', (identifier,)).fetchone()
        if row is None:
            raise ApiError('Record not found.', 404)
        if (row['archived_at'] is not None) == archived:
            return jsonify({'ok': True, 'unchanged': True})
        scope = {
            'programmes': 'o.course_id IN (SELECT id FROM courses WHERE programme_id=?)',
            'semesters': 'o.semester_id=?',
            'courses': 'o.course_id=?',
            'offerings': 'o.id=?',
        }[kind]
        stamp = now()
        if archived:
            busy = db.execute('''SELECT 1 FROM class_sessions s JOIN course_offerings o ON o.id=s.offering_id WHERE ''' + scope + '''
              AND (EXISTS(SELECT 1 FROM windows w WHERE w.session_id=s.id AND w.cancelled=0 AND w.closed_at IS NULL AND w.closes_at>?)
              OR EXISTS(SELECT 1 FROM attempts a WHERE a.session_id=s.id AND a.status='OPEN' AND a.deadline>?)) LIMIT 1''',
              (identifier, stamp, stamp)).fetchone()
            if busy:
                raise ApiError('Close checkpoints and let accepted attempts finish before archiving.', 409, 'SESSION_BUSY')
            db.execute('UPDATE windows SET closed_at=COALESCE(closed_at,?) WHERE session_id IN (SELECT s.id FROM class_sessions s JOIN course_offerings o ON o.id=s.offering_id WHERE ' + scope + ')', (stamp, identifier))
        db.execute(f'UPDATE {table} SET archived_at=? WHERE id=?', (stamp if archived else None, identifier))
        audit(db, g.user['id'], ACADEMIC_ARCHIVE_ACTIONS[(kind, archived)], identifier, stamp=stamp)
    return jsonify({'ok': True})


@academics.post('/sessions/<session_id>/offering')
@require_user('admin')
def attach_session(session_id):
    from .common import session_access
    data = body()
    identifier = text(data, 'offering_id')
    held_on = iso_date(data, 'held_on') if data.get('held_on') not in (None, '') else None
    with transaction() as db:
        structure_lock(db, True)
        row = offering_access(identifier, manage=True, writable=True, lock_offering=True)
        session = session_access(session_id, manage=True)
        if session['offering_id'] is not None:
            raise ApiError('This session already belongs to a course.', 409)
        if session['professor_id'] != row['professor_id']:
            raise ApiError('The session and offering must have the same professor.', 409)
        if held_on is not None and not row['starts_on'] <= held_on <= row['ends_on']:
            raise ApiError('Class date must be within the semester.')
        stamp = now()
        if (db.execute("SELECT 1 FROM windows WHERE session_id=? AND cancelled=0 AND closed_at IS NULL AND closes_at>?", (session_id, stamp)).fetchone()
                or db.execute("SELECT 1 FROM attempts WHERE session_id=? AND status='OPEN' AND deadline>?", (session_id, stamp)).fetchone()):
            raise ApiError('Close checkpoints and finish attempts before assigning a course.', 409, 'SESSION_BUSY')
        if db.execute('''SELECT 1 FROM enrolments e WHERE e.session_id=? AND NOT EXISTS(
            SELECT 1 FROM course_enrolments ce WHERE ce.offering_id=? AND ce.user_id=e.user_id)''', (session_id, identifier)).fetchone():
            raise ApiError('Add the session students to the course roster before assigning it.', 409)
        if held_on is not None:
            db.execute('UPDATE class_sessions SET offering_id=?,held_on=? WHERE id=?', (identifier, held_on, session_id))
        else:
            db.execute('UPDATE class_sessions SET offering_id=? WHERE id=?', (identifier, session_id))
        audit(db, g.user['id'], SESSION_COURSE_ASSIGNED, session_id, {'offering_id': identifier, 'held_on': held_on}, stamp=stamp)
    return jsonify({'ok': True})


@academics.get('/offerings/<identifier>/overview')
@require_user()
def offering_overview(identifier):
    limit, offset, _, pattern = page_request(default=50)
    if limit > 100:
        raise ApiError('Page size must be at most 100.')
    try:
        session_limit = int(request.args.get('session_limit', 50))
        session_offset = int(request.args.get('session_offset', 0))
    except ValueError:
        raise ApiError('Session pagination values must be integers.')
    if not 1 <= session_limit <= 100 or not 0 <= session_offset <= 1_000_000:
        raise ApiError('Session page size must be 1..100 and session offset 0..1000000.')
    status_filter = (request.args.get('status') or 'all').strip().lower()
    valid_statuses = ('all', 'attention', 'on_time', 'late', 'absent', 'pending', 'incomplete')
    if status_filter not in valid_statuses:
        raise ApiError('Invalid status filter.')
    with read_snapshot() as db:
        row = offering_access(identifier)
        item = offering_json(row)
        item['summary'] = summary(identifier)
        stamp = now()
        if g.user['role'] == 'student':
            student_status_where = {
                'all': '1=1',
                'attention': "(r.result IN ('ABSENT','PENDING_REVIEW') OR r.result IS NULL OR r.open_review=1)",
                'on_time': "(r.result='PRESENT' AND r.timing='ON_TIME')",
                'late': "(r.result='PRESENT' AND r.timing='LATE')",
                'absent': "r.result='ABSENT'",
                'pending': "(r.result='PENDING_REVIEW' OR r.open_review=1)",
                'incomplete': 'r.result IS NULL',
            }[status_filter]
            clauses = ['s.offering_id=?', 'e.user_id=?']
            rows = list(db.execute(
                'WITH records AS (' + record_query(clauses) + ''')
                SELECT s.id,s.title,s.held_on,s.cancelled,s.archived_at,
                       r.start_stage,r.end_stage,r.result,r.timing,r.open_review
                FROM records r JOIN class_sessions s ON s.id=r.session_id
                WHERE ''' + student_status_where + '''
                ORDER BY CASE WHEN s.held_on IS NULL THEN 1 ELSE 0 END,s.held_on ASC,s.created_at ASC,s.id
                LIMIT ? OFFSET ?''',
                [stamp, stamp, stamp, identifier, g.user['id'], session_limit + 1, session_offset],
            ))
            totals = {
                'sessions_held': item['summary']['sessions'],
                'present_on_time': max(0, item['summary']['present'] - item['summary']['late']),
                'present_late': item['summary']['late'],
                'absent': item['summary']['absent'],
                'pending': item['summary']['pending'],
                'incomplete': item['summary']['incomplete'],
                'open_reviews': item['summary']['open_reviews'],
            }
            sessions_list = []
            for r in rows[:session_limit]:
                state = r['result']
                timing = r['timing'] if state == 'PRESENT' else None
                checkpoints = [stage for stage in (r['start_stage'], r['end_stage']) if stage]
                sessions_list.append({
                    'id': r['id'],
                    'title': r['title'],
                    'held_on': r['held_on'],
                    'cancelled': bool(r['cancelled']),
                    'archived': r['archived_at'] is not None,
                    'checkpoints': checkpoints,
                    'state': state,
                    'timing': timing,
                    'open_review': bool(r['open_review']),
                })
            return jsonify({
                'offering': item,
                'scope': 'student',
                'totals': totals,
                'sessions': sessions_list,
                'sessions_page': page_info(rows, session_limit, session_offset),
                'students': [],
            })

        can_view_roster = bool(item['can_manage'] or item['instructor_role'] == 'ta')
        if can_view_roster:
            item['active_students'] = db.execute(
                'SELECT count(*) FROM course_enrolments ce JOIN users u ON u.id=ce.user_id WHERE ce.offering_id=? AND ce.active=1 AND u.active=1',
                (identifier,),
            ).fetchone()[0]
        s_clauses = ['s.offering_id=?']
        s_args = [identifier]
        if g.user['role'] == 'professor':
            s_clauses.append('(s.professor_id=? OR EXISTS(SELECT 1 FROM offering_instructors oi WHERE oi.offering_id=s.offering_id AND oi.user_id=?))')
            s_args.extend([g.user['id'], g.user['id']])
        s_where = ' AND '.join(s_clauses)

        session_rows = list(db.execute(
            'WITH records AS (' + record_query(s_clauses) + ''')
            SELECT s.id,s.title,s.held_on,s.cancelled,s.archived_at,
                   COUNT(r.user_id) AS enrolled,
                   COALESCE(SUM(CASE WHEN r.result='PRESENT' AND r.timing='ON_TIME' THEN 1 ELSE 0 END),0) AS present_on_time,
                   COALESCE(SUM(CASE WHEN r.result='PRESENT' AND r.timing='LATE' THEN 1 ELSE 0 END),0) AS present_late,
                   COALESCE(SUM(CASE WHEN r.result='ABSENT' THEN 1 ELSE 0 END),0) AS absent,
                   COALESCE(SUM(CASE WHEN r.result='PENDING_REVIEW' THEN 1 ELSE 0 END),0) AS pending,
                   COALESCE(SUM(CASE WHEN r.user_id IS NOT NULL AND r.result IS NULL THEN 1 ELSE 0 END),0) AS incomplete,
                   COALESCE(SUM(COALESCE(r.open_review,0)),0) AS open_reviews
            FROM class_sessions s LEFT JOIN records r ON r.session_id=s.id
            WHERE ''' + s_where + '''
            GROUP BY s.id,s.title,s.held_on,s.cancelled,s.archived_at,s.created_at
            ORDER BY CASE WHEN s.held_on IS NULL THEN 1 ELSE 0 END,s.held_on ASC,s.created_at ASC,s.id
            LIMIT ? OFFSET ?''',
            [stamp, stamp, stamp, *s_args, *s_args, session_limit + 1, session_offset],
        ))
        sessions_list = [{
            'id': r['id'],
            'title': r['title'],
            'held_on': r['held_on'],
            'cancelled': bool(r['cancelled']),
            'archived': r['archived_at'] is not None,
            'enrolled': r['enrolled'],
            'present_on_time': r['present_on_time'],
            'present_late': r['present_late'],
            'absent': r['absent'],
            'pending': r['pending'],
            'incomplete': r['incomplete'],
            'open_reviews': r['open_reviews'],
        } for r in session_rows[:session_limit]]

        totals = {
            'sessions_held': item['summary']['sessions'],
            'records': item['summary']['records'],
            'present_on_time': max(0, item['summary']['present'] - item['summary']['late']),
            'present_late': item['summary']['late'],
            'absent': item['summary']['absent'],
            'pending': item['summary']['pending'],
            'incomplete': item['summary']['incomplete'],
            'open_reviews': item['summary']['open_reviews'],
        }
        if can_view_roster:
            totals['active_students'] = item['active_students']

        status_having = {
            'all': '1=1',
            'attention': "(COALESCE(SUM(CASE WHEN r.user_id IS NOT NULL AND (r.result IN ('ABSENT','PENDING_REVIEW') OR r.result IS NULL) THEN 1 ELSE 0 END),0) > 0 OR COALESCE(SUM(COALESCE(r.open_review,0)),0) > 0)",
            'on_time': "COALESCE(SUM(CASE WHEN r.result='PRESENT' AND r.timing='ON_TIME' THEN 1 ELSE 0 END),0) > 0",
            'late': "COALESCE(SUM(CASE WHEN r.result='PRESENT' AND r.timing='LATE' THEN 1 ELSE 0 END),0) > 0",
            'absent': "COALESCE(SUM(CASE WHEN r.result='ABSENT' THEN 1 ELSE 0 END),0) > 0",
            'pending': "(COALESCE(SUM(CASE WHEN r.result='PENDING_REVIEW' THEN 1 ELSE 0 END),0) > 0 OR COALESCE(SUM(COALESCE(r.open_review,0)),0) > 0)",
            'incomplete': "COALESCE(SUM(CASE WHEN r.user_id IS NOT NULL AND r.result IS NULL THEN 1 ELSE 0 END),0) > 0",
        }[status_filter]

        membership_clause = (
            '(EXISTS(SELECT 1 FROM course_enrolments ce WHERE ce.offering_id=? AND ce.user_id=u.id AND ce.active=1) '
            'OR EXISTS(SELECT 1 FROM enrolments e JOIN class_sessions s ON s.id=e.session_id WHERE e.user_id=u.id AND ' + s_where + '))'
            if can_view_roster
            else 'EXISTS(SELECT 1 FROM enrolments e JOIN class_sessions s ON s.id=e.session_id WHERE e.user_id=u.id AND ' + s_where + ')'
        )
        membership_args = ([identifier, *s_args] if can_view_roster else [*s_args])

        student_rows = list(db.execute(
            'WITH records AS (' + record_query(s_clauses) + ''')
            SELECT u.id,u.reference,u.name,u.active,
                   p.code AS programme_code,p.level AS programme_level,
                   COUNT(r.session_id) AS sessions,
                   COALESCE(SUM(CASE WHEN r.result='PRESENT' AND r.timing='ON_TIME' THEN 1 ELSE 0 END),0) AS present_on_time,
                   COALESCE(SUM(CASE WHEN r.result='PRESENT' AND r.timing='LATE' THEN 1 ELSE 0 END),0) AS present_late,
                   COALESCE(SUM(CASE WHEN r.result='ABSENT' THEN 1 ELSE 0 END),0) AS absent,
                   COALESCE(SUM(CASE WHEN r.result='PENDING_REVIEW' THEN 1 ELSE 0 END),0) AS pending,
                   COALESCE(SUM(CASE WHEN r.user_id IS NOT NULL AND r.result IS NULL THEN 1 ELSE 0 END),0) AS incomplete,
                   COALESCE(SUM(COALESCE(r.open_review,0)),0) AS open_reviews
            FROM users u
            LEFT JOIN programmes p ON p.id=u.programme_id
            LEFT JOIN records r ON r.user_id=u.id
            WHERE (LOWER(u.name) LIKE ? ESCAPE '\\' OR LOWER(u.reference) LIKE ? ESCAPE '\\')
              AND ''' + membership_clause + '''
            GROUP BY u.id,u.reference,u.name,u.active,p.code,p.level
            HAVING ''' + status_having + '''
            ORDER BY u.reference,u.id
            LIMIT ? OFFSET ?''',
            [stamp, stamp, stamp, *s_args, pattern, pattern, *membership_args, limit + 1, offset],
        ))
        students_list = [{
            'id': r['id'],
            'reference': r['reference'],
            'name': r['name'],
            'active': bool(r['active']),
            'programme_code': r['programme_code'],
            'programme_level': r['programme_level'],
            'sessions': r['sessions'],
            'present_on_time': r['present_on_time'],
            'present_late': r['present_late'],
            'absent': r['absent'],
            'pending': r['pending'],
            'incomplete': r['incomplete'],
            'open_reviews': r['open_reviews'],
        } for r in student_rows[:limit]]

        return jsonify({
            'offering': item,
            'scope': 'staff',
            'totals': totals,
            'sessions': sessions_list,
            'sessions_page': page_info(session_rows, session_limit, session_offset),
            'students': students_list,
            'students_page': page_info(student_rows, limit, offset),
        })


@academics.get('/offerings/<identifier>/register')
@require_user('admin', 'professor')
def course_register(identifier):
    limit, offset, _, pattern = page_request(default=25)
    if limit > 25:
        raise ApiError('Register student page size must be at most 25.')
    try:
        session_offset = int(request.args.get('session_offset', 0))
    except ValueError:
        raise ApiError('Session offset must be an integer.')
    if not 0 <= session_offset <= 1000000:
        raise ApiError('Invalid session offset.')
    with read_snapshot() as db:
        offering_access(identifier)
        clauses = ['s.offering_id=?']; args = [identifier]
        if g.user['role'] == 'professor':
            clauses.append('(s.professor_id=? OR EXISTS(SELECT 1 FROM offering_instructors oi WHERE oi.offering_id=s.offering_id AND oi.user_id=?))')
            args.extend([g.user['id'], g.user['id']])
        scope = ' AND '.join(clauses)
        # Explicit NULLS LAST ordering keeps SQLite and PostgreSQL parity for undated mapped sessions.
        sessions = list(db.execute(
            'SELECT s.id,s.title,s.held_on FROM class_sessions s WHERE ' + scope +
            ' ORDER BY CASE WHEN s.held_on IS NULL THEN 1 ELSE 0 END,s.held_on DESC,s.created_at DESC,s.id LIMIT 11 OFFSET ?',
            [*args, session_offset]))
        users = list(db.execute("""SELECT u.id,u.reference,u.name,p.code AS programme_code,p.level AS programme_level
          FROM users u LEFT JOIN programmes p ON p.id=u.programme_id WHERE
          (LOWER(u.name) LIKE ? ESCAPE '\\' OR LOWER(u.reference) LIKE ? ESCAPE '\\')
          AND EXISTS(SELECT 1 FROM enrolments e JOIN class_sessions s ON s.id=e.session_id WHERE e.user_id=u.id AND """ + scope +
          ') ORDER BY u.reference,u.id LIMIT ? OFFSET ?', [pattern, pattern, *args, limit+1, offset]))
        values = []; selected_sessions = sessions[:10]; selected_users = users[:limit]
        if selected_sessions and selected_users:
            where = ['s.id IN (' + ','.join('?' for _ in selected_sessions) + ')',
                     'e.user_id IN (' + ','.join('?' for _ in selected_users) + ')']
            stamp = now()
            rows = db.execute(record_query(where), [stamp, stamp, stamp, *[r['id'] for r in selected_sessions], *[r['id'] for r in selected_users]])
            for row in rows:
                item = dict(row)
                if item['result'] != 'PRESENT':
                    item['timing'] = None
                values.append(item)
    return jsonify({'students': [dict(r) for r in selected_users], 'sessions': [dict(r) for r in selected_sessions],
                    'records': values, 'page': page_info(users, limit, offset), 'session_page': page_info(sessions, 10, session_offset)})
