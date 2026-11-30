from functools import wraps
import hashlib
import ipaddress
import json
import math
import secrets
import time

from flask import current_app, g, request

from .db import get_db, transaction, is_postgres, lock_resource


class ApiError(Exception):
    def __init__(self, message, status=400, code='INVALID_REQUEST'):
        self.message, self.status, self.code = message, status, code
        super().__init__(message)


def now():
    if 'CLOCK' not in current_app.config and current_app.config.get('DATABASE_URL'):
        return get_db().execute('SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision').fetchone()[0]
    return float(current_app.config.get('CLOCK', time.time)())


def uid():
    return secrets.token_urlsafe(24)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def parse_trusted_proxies(raw):
    networks = []
    if not raw:
        return networks
    for entry in str(raw).split(','):
        token = entry.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError as exc:
            raise ValueError(f'Invalid TRUSTED_PROXY_IPS entry: {token}') from exc
    return networks


def client_ip():
    """Return the effective client IP, honouring X-Forwarded-For only from explicit trusted proxies."""
    remote = request.remote_addr or 'unknown'
    networks = current_app.config.get('TRUSTED_PROXY_NETWORKS') or ()
    if not networks:
        return remote
    try:
        peer = ipaddress.ip_address(remote)
    except ValueError:
        return remote
    if not any(peer in net for net in networks):
        return remote
    forwarded = request.headers.get('X-Forwarded-For', '')
    hops = [part.strip() for part in forwarded.split(',') if part.strip()]
    for candidate in reversed(hops):
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            return remote
        if not any(address in net for net in networks):
            return str(address)
    return str(ipaddress.ip_address(hops[0])) if hops else remote


def body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError('A JSON object is required.')
    return data


def text(data, key, max_length=120):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise ApiError(f'{key} is required and must be at most {max_length} characters.')
    return value.strip()


def number(data, key, minimum=None, maximum=None):
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ApiError(f'{key} must be a finite number.')
    if minimum is not None and value < minimum or maximum is not None and value > maximum:
        raise ApiError(f'{key} is outside its allowed range.')
    return float(value)


def page_request(default=50):
    try:
        limit = int(request.args.get('limit', default)); offset = int(request.args.get('offset', 0))
    except ValueError:
        raise ApiError('Pagination values must be integers.')
    if not 1 <= limit <= 100 or not 0 <= offset <= 1000000:
        raise ApiError('Page size must be 1..100 and offset 0..1000000.')
    query = request.args.get('q', '').strip()
    if len(query) > 120: raise ApiError('Search text must be at most 120 characters.')
    pattern = '%' + query.lower().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    return limit, offset, query, pattern


def page_info(rows, limit, offset):
    return {'limit': limit, 'offset': offset, 'has_more': len(rows) > limit,
            'next_offset': offset + limit if len(rows) > limit else None}


def audit(db, actor, action, target, details=None, stamp=None):
    # Callers pass structured, whitelisted metadata, never request payloads.
    db.execute('INSERT INTO audit(actor_id,action,target,details,created_at) VALUES(?,?,?,?,?)',
               (actor, action, target, json.dumps(details or {}, sort_keys=True), now() if stamp is None else stamp))


class DatabaseRateLimiter:
    """Shared database-backed rate limiter; replaceable via app.extensions['rate_limiter']."""

    def consume(self, bucket, identity, limit, window_seconds=60):
        key = digest(f'{bucket}:{identity}')
        with transaction() as db:
            lock_resource(db, 'rate', key)
            stamp = now()
            row = db.execute('SELECT started_at,count FROM rate_limits WHERE key=?', (key,)).fetchone()
            if row is None or stamp >= row['started_at'] + window_seconds:
                db.execute('''INSERT INTO rate_limits(key,started_at,count) VALUES(?,?,1) ON CONFLICT(key)
                    DO UPDATE SET started_at=excluded.started_at,count=1''', (key, stamp))
            elif row['count'] >= limit:
                raise ApiError('Too many attempts. Retry shortly; this is not an absence.', 429, 'RETRY_LATER')
            else:
                db.execute('UPDATE rate_limits SET count=count+1 WHERE key=?', (key,))


_DEFAULT_LIMITER = DatabaseRateLimiter()


def limited(bucket, identity, limit, window_seconds=60):
    limiter = current_app.extensions.get('rate_limiter', _DEFAULT_LIMITER)
    limiter.consume(bucket, identity, limit, window_seconds=window_seconds)


def prune_ephemeral_rows(db, stamp=None):
    """Remove expired ephemeral tokens/challenges/counters and unreferenced expired auth rows."""
    cutoff = now() if stamp is None else stamp
    counts = {}
    counts['qr_tokens'] = db.execute('DELETE FROM qr_tokens WHERE expires_at<?', (cutoff,)).rowcount
    counts['auth_challenges'] = db.execute('DELETE FROM auth_challenges WHERE expires_at<?', (cutoff,)).rowcount
    counts['rate_limits'] = db.execute('DELETE FROM rate_limits WHERE started_at<?', (cutoff - 60,)).rowcount
    # Keep login_sessions referenced by attempts for foreign-key/history integrity.
    counts['login_sessions'] = db.execute('''DELETE FROM login_sessions WHERE expires_at<?
        AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.login_hash=login_sessions.hash)''', (cutoff - 3600,)).rowcount
    counts['invitations'] = db.execute('''DELETE FROM invitations WHERE (used_at IS NOT NULL OR expires_at<?)
        AND expires_at<? AND NOT EXISTS(SELECT 1 FROM auth_challenges c WHERE c.invitation_hash=invitations.hash)''',
        (cutoff, cutoff - 3600)).rowcount
    return counts


def require_user(*roles):
    def decorate(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            session_hash = digest(request.cookies.get('attendance_session', ''))
            row = get_db().execute('''SELECT u.*, s.hash AS login_hash, s.csrf_hash, s.expires_at,
                s.credential_id AS login_credential_id
                FROM login_sessions s JOIN users u ON u.id=s.user_id
                WHERE s.hash=? AND u.active=1 AND s.expires_at>?
                  AND (s.credential_id IS NULL OR EXISTS(
                      SELECT 1 FROM credentials c WHERE c.id=s.credential_id AND c.user_id=u.id AND c.revoked=0))''',
                (session_hash, now())).fetchone()
            if row is None:
                raise ApiError('Sign in with your registered passkey.', 401, 'AUTH_REQUIRED')
            if roles and row['role'] not in roles:
                raise ApiError('This action is not permitted for your account.', 403, 'FORBIDDEN')
            if request.method not in ('GET', 'HEAD', 'OPTIONS'):
                csrf = request.headers.get('X-CSRF-Token', '')
                if not secrets.compare_digest(digest(csrf), row['csrf_hash']):
                    raise ApiError('Refresh the page before retrying.', 403, 'CSRF_REQUIRED')
            g.user = row
            return fn(*args, **kwargs)
        return wrapper
    return decorate


def session_access(session_id, manage=False, lock_mode=None):
    from .academics import structure_lock
    db = get_db()
    structure_lock(db)
    if is_postgres(db) and db.mode == 'write':
        shared = (lock_mode == 'shared') if lock_mode is not None else (not manage)
        lock_resource(db, 'session', session_id, shared=shared)
    session = db.execute('SELECT * FROM class_sessions WHERE id=?', (session_id,)).fetchone()
    if session is None:
        raise ApiError('Session not found.', 404, 'NOT_FOUND')
    user = g.user
    co_staff = (user['role'] == 'professor' and session['offering_id'] is not None and db.execute(
        'SELECT 1 FROM offering_instructors WHERE offering_id=? AND user_id=?',
        (session['offering_id'], user['id'])).fetchone() is not None)
    manager = user['role'] == 'admin' or (user['role'] == 'professor' and (session['professor_id'] == user['id'] or co_staff))
    enrolled = user['role'] == 'student' and db.execute(
        'SELECT 1 FROM enrolments WHERE session_id=? AND user_id=?', (session_id, user['id'])).fetchone()
    if (manage and not manager) or (not manage and not (manager or enrolled)):
        raise ApiError('You are not assigned to this session.', 403, 'FORBIDDEN')
    return session
