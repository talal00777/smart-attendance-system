"""Configurable, opt-in D6 retention and ephemeral cleanup hooks.

Automatic deletion of attendance or audit records is disabled by default until
the institution records an approved D6 retention schedule.
"""
from .common import audit, now, prune_ephemeral_rows


def _positive_days(value, label):
    if value is None or value == '':
        return None
    days = int(value)
    if days <= 0:
        raise ValueError(f'{label} must be a positive number of days.')
    return days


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
        'deleted': {'unreferenced_failed_attempts': 0, 'attendance': 0, 'audit': 0},
    }

    if execute:
        summary['ephemeral'] = prune_ephemeral_rows(db, stamp=cutoff_now)
    else:
        summary['ephemeral'] = {
            'qr_tokens': db.execute('SELECT count(*) FROM qr_tokens WHERE expires_at<?', (cutoff_now,)).fetchone()[0],
            'auth_challenges': db.execute('SELECT count(*) FROM auth_challenges WHERE expires_at<?', (cutoff_now,)).fetchone()[0],
            'rate_limits': db.execute('SELECT count(*) FROM rate_limits WHERE started_at<?', (cutoff_now - 60,)).fetchone()[0],
            'login_sessions': db.execute('''SELECT count(*) FROM login_sessions WHERE expires_at<?
                AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.login_hash=login_sessions.hash)''', (cutoff_now - 3600,)).fetchone()[0],
            'invitations': db.execute('''SELECT count(*) FROM invitations WHERE (used_at IS NOT NULL OR expires_at<?)
                AND expires_at<? AND NOT EXISTS(SELECT 1 FROM auth_challenges c WHERE c.invitation_hash=invitations.hash)''',
                (cutoff_now, cutoff_now - 3600)).fetchone()[0],
        }

    if attempts_days is not None:
        cutoff = cutoff_now - attempts_days * 86400
        # Never delete attempts referenced by verified checkpoints.
        where = '''accepted_at<? AND status!='OPEN'
            AND NOT EXISTS(SELECT 1 FROM checkpoints c WHERE c.attempt_id=attempts.id)'''
        summary['eligible']['unreferenced_failed_attempts'] = db.execute(
            f'SELECT count(*) FROM attempts WHERE {where}', (cutoff,)).fetchone()[0]
        if execute and confirm_policy:
            summary['deleted']['unreferenced_failed_attempts'] = db.execute(
                f'DELETE FROM attempts WHERE {where}', (cutoff,)).rowcount

    if attendance_days is not None:
        cutoff = cutoff_now - attendance_days * 86400
        summary['eligible']['attendance'] = db.execute(
            'SELECT count(*) FROM attendance WHERE updated_at<?', (cutoff,)).fetchone()[0]
        if execute and confirm_policy:
            summary['deleted']['attendance'] = db.execute(
                'DELETE FROM attendance WHERE updated_at<?', (cutoff,)).rowcount

    if audit_days is not None:
        cutoff = cutoff_now - audit_days * 86400
        summary['eligible']['audit'] = db.execute(
            'SELECT count(*) FROM audit WHERE created_at<?', (cutoff,)).fetchone()[0]
        if execute and confirm_policy:
            summary['deleted']['audit'] = db.execute(
                'DELETE FROM audit WHERE created_at<?', (cutoff,)).rowcount

    if execute:
        audit(db, None, 'RETENTION_APPLIED', 'system',
              {'confirm_policy': bool(confirm_policy), 'deleted': summary['deleted'], 'ephemeral': summary['ephemeral']},
              stamp=cutoff_now)
    return summary
