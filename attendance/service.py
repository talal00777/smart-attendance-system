from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from .auth import hash_secret
from .db import get_db
from .geo import evaluate_geofence


@dataclass(frozen=True)
class ServiceResult:
    status_code: int
    payload: dict


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso_now(now: datetime | None = None) -> str:
    return (now or utc_now()).astimezone(timezone.utc).isoformat()


def _record_attempt(student_id, session_id, outcome, geofence_result, reason, now):
    db = get_db()
    db.execute(
        """INSERT INTO checkin_attempts
           (student_id, session_id, outcome, geofence_result, reason, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (student_id, session_id, outcome, geofence_result, reason, iso_now(now)),
    )
    db.commit()


def _find_session_by_code(code: str):
    return get_db().execute(
        'SELECT * FROM sessions WHERE code_hash = ?',
        (hash_secret(code),),
    ).fetchone()


def process_checkin(*, student, data: dict, now: datetime | None = None) -> ServiceResult:
    now = now or utc_now()
    code = str(data.get('session_code') or '').strip()
    if not code:
        return ServiceResult(400, {'state': 'INVALID_CODE', 'message': 'A session code is required.'})

    session = _find_session_by_code(code)
    if session is None:
        _record_attempt(student['id'], None, 'INVALID_CODE', None, 'Unknown session code.', now)
        return ServiceResult(400, {'state': 'INVALID_CODE', 'message': 'The session code is invalid.'})

    if session['revoked']:
        _record_attempt(student['id'], session['id'], 'INVALID_CODE', None, 'Session code is revoked.', now)
        return ServiceResult(400, {'state': 'INVALID_CODE', 'message': 'The session code has been revoked.'})

    if now > parse_utc(session['code_expires_at']):
        _record_attempt(student['id'], session['id'], 'INVALID_CODE', None, 'Session code has expired.', now)
        return ServiceResult(400, {'state': 'INVALID_CODE', 'message': 'The session code has expired.'})

    if not (parse_utc(session['starts_at']) <= now <= parse_utc(session['ends_at'])):
        _record_attempt(student['id'], session['id'], 'SESSION_INACTIVE', None, 'Attendance session is not active.', now)
        return ServiceResult(400, {'state': 'SESSION_INACTIVE', 'message': 'The attendance session is not active.'})

    db = get_db()
    existing = db.execute(
        """SELECT * FROM attendance_records
           WHERE student_id = ? AND session_id = ?""",
        (student['id'], session['id']),
    ).fetchone()
    if existing is not None and existing['state'] == 'PRESENT':
        return ServiceResult(200, {
            'state': 'PRESENT',
            'message': 'Attendance was already confirmed for this session.',
            'duplicate': True,
        })

    decision = evaluate_geofence(
        latitude=data.get('latitude'),
        longitude=data.get('longitude'),
        accuracy_m=data.get('accuracy_m'),
        center_lat=session['center_lat'],
        center_lon=session['center_lon'],
        radius_m=session['radius_m'],
    )

    if decision.result == 'UNAVAILABLE':
        _record_attempt(student['id'], session['id'], 'VERIFICATION_FAILED', 'UNAVAILABLE', decision.reason, now)
        return ServiceResult(422, {
            'state': 'VERIFICATION_FAILED',
            'message': 'Location could not be verified. Please retry; this is not recorded as an absence.',
        })

    if decision.result == 'OUTSIDE':
        _record_attempt(student['id'], session['id'], 'OUTSIDE_GEOFENCE', 'OUTSIDE', decision.reason, now)
        return ServiceResult(422, {
            'state': 'OUTSIDE_GEOFENCE',
            'message': 'The location is confidently outside the permitted geofence. No final absence was created.',
        })

    if decision.result == 'UNCERTAIN':
        stamp = iso_now(now)
        if existing is None:
            db.execute(
                """INSERT INTO attendance_records
                   (student_id, session_id, state, geofence_result, created_at, updated_at)
                   VALUES (?, ?, 'PENDING_REVIEW', 'UNCERTAIN', ?, ?)""",
                (student['id'], session['id'], stamp, stamp),
            )
        elif existing['state'] != 'PRESENT':
            db.execute(
                """UPDATE attendance_records
                   SET state = 'PENDING_REVIEW', geofence_result = 'UNCERTAIN', updated_at = ?
                   WHERE id = ?""",
                (stamp, existing['id']),
            )
        db.commit()
        _record_attempt(student['id'], session['id'], 'PENDING_REVIEW', 'UNCERTAIN', decision.reason, now)
        return ServiceResult(202, {
            'state': 'PENDING_REVIEW',
            'message': 'GPS uncertainty overlaps the geofence boundary. Human review is required.',
        })

    stamp = iso_now(now)
    if existing is None:
        db.execute(
            """INSERT INTO attendance_records
               (student_id, session_id, state, geofence_result, created_at, updated_at)
               VALUES (?, ?, 'PRESENT', 'INSIDE', ?, ?)""",
            (student['id'], session['id'], stamp, stamp),
        )
    else:
        db.execute(
            """UPDATE attendance_records
               SET state = 'PRESENT', geofence_result = 'INSIDE', updated_at = ?
               WHERE id = ?""",
            (stamp, existing['id']),
        )
    db.commit()
    _record_attempt(student['id'], session['id'], 'PRESENT', 'INSIDE', decision.reason, now)
    return ServiceResult(200, {'state': 'PRESENT', 'message': 'Attendance confirmed.'})
