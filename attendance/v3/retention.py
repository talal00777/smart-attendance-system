"""Configurable, opt-in D6 retention and ephemeral cleanup hooks.

Automatic deletion of attendance or audit records is disabled by default until
the institution records an approved D6 retention schedule.
"""
from .audit_events import RETENTION_APPLIED
from .common import audit, now, prune_ephemeral_rows
from .db import lock_resource

_ATTENDANCE_CHUNK_SIZE = 100

_ELIGIBLE_ATTENDANCE_WHERE = """
    a.updated_at < ?
    AND a.locked = 1
    AND a.state IN ('PRESENT', 'ABSENT')
    AND NOT EXISTS(
        SELECT 1 FROM review_requests rr
        WHERE rr.user_id = a.user_id AND rr.session_id = a.session_id
          AND (rr.open = 1 OR rr.created_at >= ?)
    )
    AND NOT EXISTS(
        SELECT 1 FROM windows w
        WHERE w.session_id = a.session_id
          AND w.cancelled = 0 AND w.closed_at IS NULL AND w.closes_at > ?
    )
    AND NOT EXISTS(
        SELECT 1 FROM attempts t
        WHERE t.user_id = a.user_id AND t.session_id = a.session_id
          AND (
              (t.status = 'OPEN' AND t.deadline > ?)
              OR t.accepted_at >= ?
              OR t.deadline >= ?
              OR (t.completed_at IS NOT NULL AND t.completed_at >= ?)
          )
    )
    AND NOT EXISTS(
        SELECT 1 FROM checkpoints c
        WHERE c.user_id = a.user_id AND c.session_id = a.session_id
          AND (c.completed_at >= ? OR c.accepted_at >= ?)
    )
    AND NOT EXISTS(
        SELECT 1 FROM in_person_verifications ip
        WHERE ip.user_id = a.user_id AND ip.session_id = a.session_id
          AND ip.created_at >= ?
    )
"""

_OPEN_REVIEW_EXISTS = """
    EXISTS(
        SELECT 1 FROM review_requests rr
        WHERE rr.user_id = attempts.user_id AND rr.session_id = attempts.session_id AND rr.open = 1
    )
"""

_STAGE_OR_ATTENDANCE_RESOLVED = """
    (
        EXISTS(
            SELECT 1 FROM checkpoints k
            WHERE k.user_id = attempts.user_id AND k.session_id = attempts.session_id AND k.stage = attempts.stage
        )
        OR EXISTS(
            SELECT 1 FROM in_person_verifications ip
            WHERE ip.user_id = attempts.user_id AND ip.session_id = attempts.session_id AND ip.stage = attempts.stage
        )
        OR EXISTS(
            SELECT 1 FROM attendance a
            WHERE a.user_id = attempts.user_id AND a.session_id = attempts.session_id
              AND a.locked = 1 AND a.state IN ('PRESENT', 'ABSENT')
        )
    )
"""

_ELIGIBLE_ATTEMPT_WHERE = f"""
    accepted_at < ?
    AND COALESCE(completed_at, deadline, accepted_at) < ?
    AND status != 'OPEN'
    AND NOT EXISTS(SELECT 1 FROM checkpoints c WHERE c.attempt_id = attempts.id)
    AND NOT {_OPEN_REVIEW_EXISTS}
    AND (review_required = 0 OR {_STAGE_OR_ATTENDANCE_RESOLVED})
"""

_UNRESOLVED_REVIEW_ATTEMPT_WHERE = f"""
    accepted_at < ?
    AND COALESCE(completed_at, deadline, accepted_at) < ?
    AND status != 'OPEN'
    AND NOT EXISTS(SELECT 1 FROM checkpoints c WHERE c.attempt_id = attempts.id)
    AND ({_OPEN_REVIEW_EXISTS} OR (review_required = 1 AND NOT {_STAGE_OR_ATTENDANCE_RESOLVED}))
"""


def _positive_days(value, label):
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise ValueError(f'{label} must be a positive number of days.')
    days = int(value)
    if days <= 0:
        raise ValueError(f'{label} must be a positive number of days.')
    return days


def _attendance_params(cutoff, cutoff_now):
    return (
        cutoff,
        cutoff,
        cutoff_now,
        cutoff_now,
        cutoff,
        cutoff,
        cutoff,
        cutoff,
        cutoff,
        cutoff,
    )


def apply_retention(db, config, *, execute=False, confirm_policy=False, stamp=None):
    """Inspect or execute configured retention actions; dry-run by default."""
    cutoff_now = now() if stamp is None else stamp
    attempts_days = _positive_days(config.get('RETENTION_ATTEMPTS_DAYS'), 'RETENTION_ATTEMPTS_DAYS')
    attendance_days = _positive_days(config.get('RETENTION_ATTENDANCE_DAYS'), 'RETENTION_ATTENDANCE_DAYS')
    audit_days = _positive_days(config.get('RETENTION_AUDIT_DAYS'), 'RETENTION_AUDIT_DAYS')

    summary = {
        'mode': 'execute' if execute else 'dry_run',
        'configured_days': {
            'attempts': attempts_days,
            'attendance': attendance_days,
            'audit': audit_days,
        },
        'ephemeral': {},
        'eligible': {'unreferenced_failed_attempts': 0, 'attendance': 0, 'audit': 0},
        'preserved': {
            'unresolved_review_attempts': 0,
            'unresolved_or_active_attendance': 0,
        },
        'deleted': {
            'unreferenced_failed_attempts': 0,
            'attendance': 0,
            'audit': 0,
            'checkpoints': 0,
            'in_person_verifications': 0,
            'bundle_attempts': 0,
            'review_requests': 0,
            'enrolments': 0,
        },
    }

    eligible_attendance_pairs = set()

    if attendance_days is not None:
        cutoff = cutoff_now - attendance_days * 86400
        att_params = _attendance_params(cutoff, cutoff_now)
        total_old_attendance = db.execute(
            'SELECT count(*) FROM attendance WHERE updated_at < ?',
            (cutoff,),
        ).fetchone()[0]
        rows = db.execute(
            f'SELECT a.user_id, a.session_id FROM attendance a WHERE {_ELIGIBLE_ATTENDANCE_WHERE} ORDER BY a.user_id, a.session_id',
            att_params,
        ).fetchall()
        eligible_pairs = [(r['user_id'], r['session_id']) for r in rows]
        eligible_attendance_pairs = set(eligible_pairs)
        summary['eligible']['attendance'] = len(eligible_pairs)
        summary['preserved']['unresolved_or_active_attendance'] = max(0, total_old_attendance - len(eligible_pairs))

        if execute and confirm_policy and eligible_pairs:
            for user_id in sorted({u for u, _ in eligible_pairs}):
                lock_resource(db, 'user', user_id)
            lock_resource(db, 'academic', 'structure', shared=True)
            for session_id in sorted({s for _, s in eligible_pairs}):
                lock_resource(db, 'session', session_id)

            for idx in range(0, len(eligible_pairs), _ATTENDANCE_CHUNK_SIZE):
                chunk = eligible_pairs[idx:idx + _ATTENDANCE_CHUNK_SIZE]
                chunk_pred = ' OR '.join('(a.user_id=? AND a.session_id=?)' for _ in chunk)
                chunk_args = [val for pair in chunk for val in pair]
                verified_rows = db.execute(
                    f'SELECT a.user_id, a.session_id FROM attendance a WHERE {_ELIGIBLE_ATTENDANCE_WHERE} AND ({chunk_pred})',
                    (*att_params, *chunk_args),
                ).fetchall()
                verified_pairs = [(r['user_id'], r['session_id']) for r in verified_rows]
                if not verified_pairs:
                    continue
                pred = ' OR '.join('(user_id=? AND session_id=?)' for _ in verified_pairs)
                args = [val for pair in verified_pairs for val in pair]
                summary['deleted']['checkpoints'] += db.execute(f'DELETE FROM checkpoints WHERE {pred}', args).rowcount
                summary['deleted']['in_person_verifications'] += db.execute(
                    f'DELETE FROM in_person_verifications WHERE {pred}', args
                ).rowcount
                summary['deleted']['bundle_attempts'] += db.execute(f'DELETE FROM attempts WHERE {pred}', args).rowcount
                summary['deleted']['review_requests'] += db.execute(
                    f'DELETE FROM review_requests WHERE {pred}', args
                ).rowcount
                summary['deleted']['attendance'] += db.execute(f'DELETE FROM attendance WHERE {pred}', args).rowcount
                summary['deleted']['enrolments'] += db.execute(f'DELETE FROM enrolments WHERE {pred}', args).rowcount

    if attempts_days is not None:
        cutoff = cutoff_now - attempts_days * 86400
        skip_pairs = set() if (execute and confirm_policy) else eligible_attendance_pairs
        eligible_rows = db.execute(
            f'SELECT user_id, session_id, count(*) AS cnt FROM attempts WHERE {_ELIGIBLE_ATTEMPT_WHERE} GROUP BY user_id, session_id',
            (cutoff, cutoff),
        ).fetchall()
        summary['eligible']['unreferenced_failed_attempts'] = sum(
            r['cnt'] for r in eligible_rows if (r['user_id'], r['session_id']) not in skip_pairs
        )
        preserved_rows = db.execute(
            f'SELECT user_id, session_id, count(*) AS cnt FROM attempts WHERE {_UNRESOLVED_REVIEW_ATTEMPT_WHERE} GROUP BY user_id, session_id',
            (cutoff, cutoff),
        ).fetchall()
        summary['preserved']['unresolved_review_attempts'] = sum(
            r['cnt'] for r in preserved_rows if (r['user_id'], r['session_id']) not in skip_pairs
        )
        if execute and confirm_policy:
            summary['deleted']['unreferenced_failed_attempts'] = db.execute(
                f'DELETE FROM attempts WHERE {_ELIGIBLE_ATTEMPT_WHERE}',
                (cutoff, cutoff),
            ).rowcount

    if audit_days is not None:
        cutoff = cutoff_now - audit_days * 86400
        summary['eligible']['audit'] = db.execute(
            'SELECT count(*) FROM audit WHERE created_at < ?',
            (cutoff,),
        ).fetchone()[0]
        if execute and confirm_policy:
            summary['deleted']['audit'] = db.execute(
                'DELETE FROM audit WHERE created_at < ?',
                (cutoff,),
            ).rowcount

    if execute:
        summary['ephemeral'] = prune_ephemeral_rows(db, stamp=cutoff_now)
    else:
        summary['ephemeral'] = {
            'qr_tokens': db.execute('SELECT count(*) FROM qr_tokens WHERE expires_at < ?', (cutoff_now,)).fetchone()[0],
            'auth_challenges': db.execute('SELECT count(*) FROM auth_challenges WHERE expires_at < ?', (cutoff_now,)).fetchone()[0],
            'rate_limits': db.execute('SELECT count(*) FROM rate_limits WHERE started_at < ?', (cutoff_now - 60,)).fetchone()[0],
            'login_sessions': db.execute('''SELECT count(*) FROM login_sessions WHERE expires_at < ?
                AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.login_hash = login_sessions.hash)''', (cutoff_now - 3600,)).fetchone()[0],
            'invitations': db.execute('''SELECT count(*) FROM invitations WHERE (used_at IS NOT NULL OR expires_at < ?)
                AND expires_at < ? AND NOT EXISTS(SELECT 1 FROM auth_challenges c WHERE c.invitation_hash = invitations.hash)''',
                (cutoff_now, cutoff_now - 3600)).fetchone()[0],
        }

    if execute:
        audit(
            db,
            None,
            RETENTION_APPLIED,
            'system',
            {
                'confirm_policy': bool(confirm_policy),
                'deleted': summary['deleted'],
                'preserved': summary['preserved'],
                'ephemeral': summary['ephemeral'],
            },
            stamp=cutoff_now,
        )
    return summary
