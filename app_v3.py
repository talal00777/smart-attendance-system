"""Flask application factory and account/database management commands."""
import argparse
from contextlib import closing
import json
import os
import re
from pathlib import Path
import sqlite3
import sys
import threading
import time
from urllib.parse import urlsplit

from flask import Flask, g, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from attendance.v3.audit_events import OPERATOR_CREDENTIAL_RECOVERY
from attendance.v3.auth import auth, create_user, invite_user
from attendance.v3.attendance import attendance_api
from attendance.v3.common import ApiError, audit, now, parse_trusted_proxies, prune_ephemeral_rows
from attendance.v3.db import close_db, get_db, initialize, migrate, transaction, read_snapshot, lock_resource
from attendance.v3.management import management
from attendance.v3.academics import academics
from attendance.v3.bulk_export import bulk_api
from attendance.v3.adapters import integrations_api
from attendance.v3.retention import apply_retention

ROOT = Path(__file__).resolve().parent


def _parse_hosts(raw):
    if not raw:
        return set()
    return {item.strip().lower() for item in str(raw).split(',') if item.strip()}


def _healthcheck_host_allowed(host, allowed):
    if not allowed or not host:
        return False
    if host in allowed:
        return True
    try:
        hostname = (urlsplit('http://' + host).hostname or '').lower()
    except ValueError:
        return False
    return bool(hostname) and hostname in allowed


def create_app(test_config=None):
    app = Flask(__name__)
    default_env = os.environ.get('ATTENDANCE_ENV', 'development')
    app.config.from_mapping(
        V3_DATABASE=os.environ.get('ATTENDANCE_V3_DATABASE', str(ROOT / 'instance' / 'attendance-v3.db')),
        ORIGIN=os.environ.get('ATTENDANCE_ORIGIN', 'http://localhost:5000'),
        LOGIN_TTL=8*3600,
        INVITATION_TTL_SECONDS=int(os.environ.get('ATTENDANCE_INVITATION_TTL', '900')),
        AUTH_RATE_LIMIT=int(os.environ.get('ATTENDANCE_AUTH_RATE_LIMIT', '120')),
        ACCOUNT_AUTH_RATE_LIMIT=int(os.environ.get('ATTENDANCE_ACCOUNT_AUTH_RATE_LIMIT', '30')),
        REDEEM_RATE_LIMIT=int(os.environ.get('ATTENDANCE_REDEEM_RATE_LIMIT', '30')),
        QR_RATE_LIMIT=int(os.environ.get('ATTENDANCE_QR_RATE_LIMIT', '60')),
        REVIEW_RATE_LIMIT=int(os.environ.get('ATTENDANCE_REVIEW_RATE_LIMIT', '30')),
        EXPORT_RATE_LIMIT=int(os.environ.get('ATTENDANCE_EXPORT_RATE_LIMIT', '15')),
        EXPORT_MAX_CONCURRENT=int(os.environ.get('ATTENDANCE_EXPORT_MAX_CONCURRENT', '2')),
        EXPORT_MAX_STUDENTS=int(os.environ.get('ATTENDANCE_EXPORT_MAX_STUDENTS', '500')),
        EXPORT_MAX_SESSIONS=int(os.environ.get('ATTENDANCE_EXPORT_MAX_SESSIONS', '100')),
        EXPORT_MAX_CELLS=int(os.environ.get('ATTENDANCE_EXPORT_MAX_CELLS', '25000')),
        EXPORT_MAX_ROWS=int(os.environ.get('ATTENDANCE_EXPORT_MAX_ROWS', '1000')),
        MAX_CONTENT_LENGTH=32768,
        DATABASE_URL=os.environ.get('ATTENDANCE_DATABASE_URL'),
        ENVIRONMENT=default_env,
        DB_POOL_MAX=int(os.environ.get('ATTENDANCE_DB_POOL_MAX', '8')),
        DB_POOL_MAX_WAITING=int(os.environ.get('ATTENDANCE_DB_POOL_MAX_WAITING', '64')),
        DB_POOL_TIMEOUT=float(os.environ.get('ATTENDANCE_DB_POOL_TIMEOUT', '2')),
        DB_LOCK_TIMEOUT_MS=int(os.environ.get('ATTENDANCE_DB_LOCK_TIMEOUT_MS', '2000')),
        DB_STATEMENT_TIMEOUT_MS=int(os.environ.get('ATTENDANCE_DB_STATEMENT_TIMEOUT_MS', '5000')),
        DB_SCHEMA=os.environ.get('ATTENDANCE_DB_SCHEMA', 'public'),
        TRUSTED_PROXY_IPS=os.environ.get('TRUSTED_PROXY_IPS', ''),
        HEALTHCHECK_HOSTS=os.environ.get('HEALTHCHECK_HOSTS', ''),
        AUTO_PRUNE_INTERVAL=int(os.environ.get('ATTENDANCE_AUTO_PRUNE_INTERVAL', '300')),
        TELEMETRY_LOG=os.environ.get('ATTENDANCE_TELEMETRY_LOG', '1' if default_env == 'production' else '0') == '1',
        ENABLE_TRIAL_SIGNUP=os.environ.get('ATTENDANCE_ENABLE_TRIAL_SIGNUP', '0') == '1',
        RETENTION_ATTEMPTS_DAYS=os.environ.get('ATTENDANCE_RETENTION_ATTEMPTS_DAYS'),
        RETENTION_ATTENDANCE_DAYS=os.environ.get('ATTENDANCE_RETENTION_ATTENDANCE_DAYS'),
        RETENTION_AUDIT_DAYS=os.environ.get('ATTENDANCE_RETENTION_AUDIT_DAYS'),
        OIDC_ISSUER=os.environ.get('ATTENDANCE_OIDC_ISSUER', ''),
        OIDC_CLIENT_ID=os.environ.get('ATTENDANCE_OIDC_CLIENT_ID', ''),
        OIDC_REFERENCE_CLAIM=os.environ.get('ATTENDANCE_OIDC_REFERENCE_CLAIM', 'preferred_username'),
        LTI_ISSUER=os.environ.get('ATTENDANCE_LTI_ISSUER', ''),
        LTI_CLIENT_ID=os.environ.get('ATTENDANCE_LTI_CLIENT_ID', ''),
        LTI_DEPLOYMENT_ID=os.environ.get('ATTENDANCE_LTI_DEPLOYMENT_ID', ''),
    )
    if test_config:
        app.config.update(test_config)
    for key in ('DB_POOL_MAX', 'DB_POOL_MAX_WAITING', 'DB_POOL_TIMEOUT', 'DB_LOCK_TIMEOUT_MS', 'DB_STATEMENT_TIMEOUT_MS',
                'AUTH_RATE_LIMIT', 'ACCOUNT_AUTH_RATE_LIMIT', 'REDEEM_RATE_LIMIT', 'QR_RATE_LIMIT', 'REVIEW_RATE_LIMIT'):
        if app.config[key] <= 0:
            raise ValueError(f'{key} must be positive.')
    for key in ('EXPORT_RATE_LIMIT', 'EXPORT_MAX_CONCURRENT', 'EXPORT_MAX_STUDENTS',
                'EXPORT_MAX_SESSIONS', 'EXPORT_MAX_CELLS', 'EXPORT_MAX_ROWS'):
        val = app.config[key]
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            raise ValueError(f'{key} must be a positive integer.')
    app.extensions['export_semaphore'] = threading.BoundedSemaphore(app.config['EXPORT_MAX_CONCURRENT'])
    app.extensions['_export_semaphore_limit'] = app.config['EXPORT_MAX_CONCURRENT']
    if not 60 <= app.config['INVITATION_TTL_SECONDS'] <= 259200:
        raise ValueError('INVITATION_TTL_SECONDS must be between 60 and 259200.')
    if app.config['AUTO_PRUNE_INTERVAL'] < 0:
        raise ValueError('AUTO_PRUNE_INTERVAL must be non-negative.')
    app.config['TRUSTED_PROXY_NETWORKS'] = parse_trusted_proxies(app.config.get('TRUSTED_PROXY_IPS', ''))
    app.config['ALLOWED_HEALTHCHECK_HOSTS'] = _parse_hosts(app.config.get('HEALTHCHECK_HOSTS', ''))
    if app.config['DATABASE_URL'] and urlsplit(app.config['DATABASE_URL']).scheme not in ('postgres', 'postgresql'):
        raise ValueError('ATTENDANCE_DATABASE_URL must select PostgreSQL.')
    if not re.fullmatch(r'[a-z][a-z0-9_]{0,62}', app.config['DB_SCHEMA']):
        raise ValueError('Invalid PostgreSQL schema name.')
    origin = urlsplit(app.config['ORIGIN'])
    if (origin.scheme not in ('http', 'https') or not origin.hostname or origin.username or origin.password
            or origin.path not in ('', '/') or origin.query or origin.fragment):
        raise ValueError('ATTENDANCE_ORIGIN must be an origin without path, credentials, query or fragment.')
    if origin.scheme == 'http' and origin.hostname not in ('localhost', '127.0.0.1'):
        raise ValueError('Non-localhost origins require trusted HTTPS.')
    app.config['ORIGIN'] = app.config['ORIGIN'].rstrip('/')
    app.config['RP_ID'] = origin.hostname
    if app.config['ENVIRONMENT'] not in ('development', 'production'):
        raise ValueError('ATTENDANCE_ENV must be development or production.')
    if app.config['ENVIRONMENT'] == 'production':
        if origin.scheme != 'https' or not app.config['DATABASE_URL']:
            raise ValueError('Production mode requires an explicit HTTPS origin and PostgreSQL database.')
        if app.config.get('CLOCK') or app.config.get('DEBUG'):
            raise ValueError('Production mode forbids injected clocks and debug mode.')
    app.teardown_appcontext(close_db)
    app.register_blueprint(auth)
    app.register_blueprint(attendance_api)
    app.register_blueprint(management)
    app.register_blueprint(academics)
    app.register_blueprint(bulk_api)
    app.register_blueprint(integrations_api)

    def _maybe_prune():
        interval = app.config.get('AUTO_PRUNE_INTERVAL', 0)
        if not interval or app.config.get('TESTING'):
            return
        monotonic_now = time.monotonic()
        if monotonic_now - app.extensions.get('last_auto_prune', 0.0) < interval:
            return
        app.extensions['last_auto_prune'] = monotonic_now
        try:
            with transaction() as db:
                prune_ephemeral_rows(db)
        except Exception:
            pass  # Cleanup must never interrupt a live user request.

    @app.before_request
    def protect_request():
        g._started = time.perf_counter()
        host = (request.host or '').lower()
        is_health_probe = request.method == 'GET' and request.path in ('/health', '/ready')
        if host != origin.netloc.lower():
            if not (is_health_probe and _healthcheck_host_allowed(host, app.config['ALLOWED_HEALTHCHECK_HOSTS'])):
                raise ApiError('Use the configured application origin.', 400, 'INVALID_HOST')
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and request.headers.get('Origin') != app.config['ORIGIN']:
            raise ApiError('Request origin is not permitted.', 403, 'INVALID_ORIGIN')

    @app.after_request
    def protect_response(response):
        if request.path.startswith('/static/'):
            response.headers['Cache-Control'] = 'public, max-age=300'
        else:
            response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Permissions-Policy'] = 'camera=(self), geolocation=(self), microphone=()'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
            "connect-src 'self'; worker-src 'self' blob:; child-src 'self' blob:; frame-src 'none'; "
            "media-src 'self' blob:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        if app.config['ORIGIN'].startswith('https://'):
            response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
        if request.method == 'POST' and request.path.startswith('/api/v3/windows/') and response.status_code < 400:
            _maybe_prune()
        if app.config.get('TELEMETRY_LOG') and not request.path.startswith('/static/'):
            duration_ms = round((time.perf_counter() - getattr(g, '_started', time.perf_counter())) * 1000, 2)
            record = {
                'event': 'http_request',
                'method': request.method,
                'route': request.url_rule.rule if request.url_rule else 'unmatched',
                'status': response.status_code,
                'duration_ms': duration_ms,
            }
            print(json.dumps(record, separators=(',', ':')), file=sys.stderr, flush=True)
        return response

    @app.errorhandler(ApiError)
    def api_error(exc):
        return jsonify({'state': exc.code, 'message': exc.message}), exc.status

    @app.errorhandler(sqlite3.IntegrityError)
    def conflict(_exc):
        return jsonify({'state': 'CONFLICT', 'message': 'The requested record conflicts with existing data.'}), 409

    @app.errorhandler(sqlite3.OperationalError)
    def unavailable(_exc):
        return jsonify({'state': 'VERIFICATION_FAILED', 'message': 'Database temporarily unavailable. Check the submitted result or retry; no absence was created.'}), 503, {'Retry-After': '1'}

    @app.errorhandler(HTTPException)
    def http_error(exc):
        return jsonify({'state': 'REQUEST_FAILED', 'message': exc.description}), exc.code

    @app.errorhandler(500)
    def server_error(_exc):
        return jsonify({'state': 'INTERNAL_ERROR', 'message': 'An unexpected server error occurred. Retry shortly; no absence was created.'}), 500

    @app.get('/')
    @app.get('/verify')
    @app.get('/courses')
    @app.get('/courses/<offering_id>')
    @app.get('/courses/<offering_id>/overview')
    @app.get('/sessions')
    @app.get('/sessions/<session_id>')
    @app.get('/exports')
    @app.get('/account')
    @app.get('/admin/academics')
    @app.get('/admin/boundaries')
    @app.get('/admin/accounts')
    @app.get('/admin/audit')
    def index(**_kwargs):
        return render_template(
            'v3.html',
            is_production=app.config['ENVIRONMENT'] == 'production',
            trial_signup=bool(app.config.get('ENABLE_TRIAL_SIGNUP')),
        )

    @app.get('/health')
    def health():
        return jsonify({'status': 'ok', 'mode': 'v3-postgresql-candidate' if app.config['DATABASE_URL'] else 'v3-local-prototype', 'server_time': time.time()})

    @app.get('/ready')
    def ready():
        if app.config['DATABASE_URL']:
            try:
                with read_snapshot() as probe:
                    if [r[0] for r in probe.execute('SELECT version FROM v3_metadata')] != [5]:
                        raise sqlite3.DatabaseError('Incompatible schema')
                    probe.execute('SELECT archived_at,offering_id,held_on,boundary_zone FROM class_sessions LIMIT 0')
                    probe.execute('SELECT offering_id,user_id FROM course_enrolments LIMIT 0')
                    probe.execute('SELECT offering_id,user_id,role FROM offering_instructors LIMIT 0')
                    probe.execute('SELECT user_id,session_id,stage,reason FROM in_person_verifications LIMIT 0')
                    probe.execute('SELECT zone_key,shape,polygon_json FROM boundaries LIMIT 0')
                    probe.execute('SELECT label,last_used_at FROM credentials LIMIT 0')
                    probe.execute('SELECT purpose FROM invitations LIMIT 0')
                    probe.execute('SELECT issued_at FROM auth_challenges LIMIT 0')
                    probe.execute('SELECT credential_id FROM login_sessions LIMIT 0')
            except sqlite3.DatabaseError:
                return jsonify({'status': 'unavailable', 'message': 'Database unavailable or schema upgrade required.'}), 503
            return jsonify({'status': 'ready', 'mode': 'v3-postgresql-candidate', 'schema_version': 5})
        # A readiness probe must not create a missing database.
        path = Path(app.config['V3_DATABASE']).resolve()
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as probe:
                if probe.execute('SELECT version FROM v3_metadata').fetchall() != [(5,)]:
                    raise sqlite3.DatabaseError('Incompatible schema')
                probe.execute('SELECT archived_at,offering_id,held_on,boundary_zone FROM class_sessions LIMIT 0')
                probe.execute('SELECT offering_id,user_id FROM course_enrolments LIMIT 0')
                probe.execute('SELECT offering_id,user_id,role FROM offering_instructors LIMIT 0')
                probe.execute('SELECT user_id,session_id,stage,reason FROM in_person_verifications LIMIT 0')
                probe.execute('SELECT zone_key,shape,polygon_json FROM boundaries LIMIT 0')
                probe.execute('SELECT label,last_used_at FROM credentials LIMIT 0')
                probe.execute('SELECT purpose FROM invitations LIMIT 0')
                probe.execute('SELECT issued_at FROM auth_challenges LIMIT 0')
                probe.execute('SELECT credential_id FROM login_sessions LIMIT 0')
        except (OSError, sqlite3.DatabaseError):
            return jsonify({'status': 'unavailable', 'message': 'Database unavailable or schema upgrade required.'}), 503
        return jsonify({'status': 'ready', 'mode': 'v3-local-prototype', 'schema_version': 5})

    return app


def main():
    parser = argparse.ArgumentParser(description='Smart Attendance v3 application and management CLI')
    parser.add_argument('command', choices=('init-db', 'migrate-db', 'create-user', 'recover-user', 'demo', 'run', 'prune-ephemeral', 'apply-retention'))
    parser.add_argument('--reference')
    parser.add_argument('--name')
    parser.add_argument('--role', choices=('student', 'professor', 'admin'))
    parser.add_argument('--identity-checked', action='store_true')
    parser.add_argument('--reason')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--confirm-policy', action='store_true')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=5000)
    args = parser.parse_args()
    app = create_app()
    with app.app_context():
        if args.command == 'init-db':
            initialize()
            print('v3 database initialised non-destructively; legacy database untouched.')
        elif args.command == 'migrate-db':
            backup = migrate()
            if app.config['DATABASE_URL']:
                print('PostgreSQL schema 5 ready. Existing application records preserved.')
            else:
                print(f'Schema 5 ready. Backup: {backup}' if backup else 'Schema 5 already current; no changes made.')
        elif args.command == 'create-user':
            if not all((args.reference, args.name, args.role)):
                parser.error('create-user requires --reference, --name and --role')
            with transaction() as db:
                identifier, invitation = create_user(db, args.reference, args.name, args.role)
            print(f'User: {identifier}\nSingle-use enrolment invitation (15 minutes): {invitation}')
        elif args.command == 'recover-user':
            if not args.reference or not args.identity_checked or not args.reason:
                parser.error('recover-user requires --reference, --identity-checked and --reason')
            with transaction() as db:
                user = db.execute('SELECT id FROM users WHERE reference=? AND active=1', (args.reference,)).fetchone()
                if user is None:
                    parser.error('Active user reference not found')
                lock_resource(db, 'user', user['id'])
                stamp = now()
                db.execute('UPDATE credentials SET revoked=1,revoked_at=COALESCE(revoked_at,?) WHERE user_id=? AND revoked=0', (stamp, user['id']))
                db.execute('UPDATE login_sessions SET expires_at=CASE WHEN expires_at<? THEN expires_at ELSE ? END WHERE user_id=?',
                           (stamp, stamp, user['id']))
                db.execute('UPDATE auth_challenges SET used=1 WHERE user_id=?', (user['id'],))
                db.execute("UPDATE attempts SET status='CANCELLED',outcome='VERIFICATION_FAILED',review_required=1 WHERE user_id=? AND status='OPEN'", (user['id'],))
                invitation = invite_user(db, user['id'], purpose='recovery', stamp=stamp)
                audit(db, None, OPERATOR_CREDENTIAL_RECOVERY, user['id'], {'reason': args.reason[:300]}, stamp=stamp)
            print(f'Replacement single-use invitation (15 minutes): {invitation}')
        elif args.command == 'demo':
            if app.config['ENVIRONMENT'] == 'production':
                parser.error('Demo provisioning is disabled in production mode. Provision authorised users individually.')
            with transaction() as db:
                accounts = [(role, *create_user(db, f'demo-{role}', f'Demo {role.title()}', role))
                            for role in ('admin', 'professor', 'student')]
            for role, identifier, invitation in accounts:
                print(f'{role}: {identifier}\nSingle-use invitation (15 minutes): {invitation}')
            print('Synthetic accounts only. Configure a boundary and assign the student to a session in the UI.')
        elif args.command == 'prune-ephemeral':
            # Attendance and audit records have a separate retention lifecycle.
            with transaction() as db:
                counts = prune_ephemeral_rows(db)
            print('Expired ephemeral records pruned; attendance/audit preserved:', json.dumps(counts, sort_keys=True))
        elif args.command == 'apply-retention':
            with transaction() as db:
                summary = apply_retention(db, app.config, execute=args.execute, confirm_policy=args.confirm_policy)
            print(json.dumps(summary, indent=2, sort_keys=True))
        else:
            if app.config['ENVIRONMENT'] == 'production':
                parser.error('Use the deployment WSGI server in production; the development server is disabled.')
            initialize()  # Fail before serving if an existing database needs migration.
            print(f'Development server: {app.config["ORIGIN"]}. Use test accounts for local development.')
            app.run(host=args.host, port=args.port, debug=False, use_reloader=False)


if __name__ == '__main__':
    main()
