"""Flask application factory and account/database management commands."""
import argparse
from contextlib import closing
import os
import re
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from attendance.v3.auth import auth, create_user, invite_user
from attendance.v3.attendance import attendance_api
from attendance.v3.common import ApiError, audit, now
from attendance.v3.db import close_db, get_db, initialize, migrate, transaction, read_snapshot, lock_resource
from attendance.v3.management import management

ROOT = Path(__file__).resolve().parent


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        V3_DATABASE=os.environ.get('ATTENDANCE_V3_DATABASE', str(ROOT / 'instance' / 'attendance-v3.db')),
        ORIGIN=os.environ.get('ATTENDANCE_ORIGIN', 'http://localhost:5000'),
        LOGIN_TTL=8*3600, AUTH_RATE_LIMIT=120, REDEEM_RATE_LIMIT=30,
        MAX_CONTENT_LENGTH=32768,
        DATABASE_URL=os.environ.get('ATTENDANCE_DATABASE_URL'),
        ENVIRONMENT=os.environ.get('ATTENDANCE_ENV', 'development'),
        DB_POOL_MAX=int(os.environ.get('ATTENDANCE_DB_POOL_MAX', '8')),
        DB_POOL_MAX_WAITING=int(os.environ.get('ATTENDANCE_DB_POOL_MAX_WAITING', '64')),
        DB_POOL_TIMEOUT=float(os.environ.get('ATTENDANCE_DB_POOL_TIMEOUT', '1')),
        DB_LOCK_TIMEOUT_MS=int(os.environ.get('ATTENDANCE_DB_LOCK_TIMEOUT_MS', '1000')),
        DB_STATEMENT_TIMEOUT_MS=int(os.environ.get('ATTENDANCE_DB_STATEMENT_TIMEOUT_MS', '5000')),
        DB_SCHEMA=os.environ.get('ATTENDANCE_DB_SCHEMA', 'public'),
    )
    if test_config:
        app.config.update(test_config)
    for key in ('DB_POOL_MAX', 'DB_POOL_MAX_WAITING', 'DB_POOL_TIMEOUT', 'DB_LOCK_TIMEOUT_MS', 'DB_STATEMENT_TIMEOUT_MS'):
        if app.config[key] <= 0:
            raise ValueError(f'{key} must be positive.')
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

    @app.before_request
    def protect_request():
        if request.host != origin.netloc:
            raise ApiError('Use the configured application origin.', 400, 'INVALID_HOST')
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and request.headers.get('Origin') != app.config['ORIGIN']:
            raise ApiError('Request origin is not permitted.', 403, 'INVALID_ORIGIN')

    @app.after_request
    def protect_response(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Permissions-Policy'] = 'camera=(self), geolocation=(self), microphone=()'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
            "connect-src 'self'; worker-src 'self' blob:; media-src 'self' blob:; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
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

    @app.get('/')
    def index():
        return render_template('v3.html')

    @app.get('/health')
    def health():
        import time
        return jsonify({'status': 'ok', 'mode': 'v3-postgresql-candidate' if app.config['DATABASE_URL'] else 'v3-local-prototype', 'server_time': time.time()})

    @app.get('/ready')
    def ready():
        if app.config['DATABASE_URL']:
            try:
                with read_snapshot() as probe:
                    if [r[0] for r in probe.execute('SELECT version FROM v3_metadata')] != [2]:
                        raise sqlite3.DatabaseError('Incompatible schema')
                    probe.execute('SELECT archived_at FROM class_sessions LIMIT 0')
                    probe.execute('SELECT issued_at FROM auth_challenges LIMIT 0')
            except sqlite3.DatabaseError:
                return jsonify({'status': 'unavailable', 'message': 'Database unavailable or schema upgrade required.'}), 503
            return jsonify({'status': 'ready', 'mode': 'v3-postgresql-candidate', 'schema_version': 2})
        # A readiness probe must not create a missing database.
        path = Path(app.config['V3_DATABASE']).resolve()
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as probe:
                if probe.execute('SELECT version FROM v3_metadata').fetchall() != [(2,)]:
                    raise sqlite3.DatabaseError('Incompatible schema')
                probe.execute('SELECT archived_at FROM class_sessions LIMIT 0')
                probe.execute('SELECT issued_at FROM auth_challenges LIMIT 0')
        except (OSError, sqlite3.DatabaseError):
            return jsonify({'status': 'unavailable', 'message': 'Database unavailable or schema upgrade required.'}), 503
        return jsonify({'status': 'ready', 'mode': 'v3-local-prototype', 'schema_version': 2})

    return app


def main():
    parser = argparse.ArgumentParser(description='Smart Attendance v3 local prototype (separate database)')
    parser.add_argument('command', choices=('init-db', 'migrate-db', 'create-user', 'recover-user', 'demo', 'run', 'prune-ephemeral'))
    parser.add_argument('--reference')
    parser.add_argument('--name')
    parser.add_argument('--role', choices=('student', 'professor', 'admin'))
    parser.add_argument('--identity-checked', action='store_true')
    parser.add_argument('--reason')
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
                print('PostgreSQL schema 2 ready. Existing application records preserved.')
            else:
                print(f'Schema 2 ready. Backup: {backup}' if backup else 'Schema 2 already current; no changes made.')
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
                db.execute('UPDATE credentials SET revoked=1 WHERE user_id=?', (user['id'],))
                db.execute('UPDATE login_sessions SET expires_at=? WHERE user_id=?', (now(), user['id']))
                db.execute("UPDATE attempts SET status='CANCELLED',review_required=1,outcome='VERIFICATION_FAILED' WHERE user_id=? AND status='OPEN'", (user['id'],))
                invitation = invite_user(db, user['id'])
                audit(db, None, 'OPERATOR_CREDENTIAL_RECOVERY', user['id'], {'reason': args.reason[:300]})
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
                db.execute('DELETE FROM qr_tokens WHERE expires_at<?', (now(),))
                db.execute('DELETE FROM auth_challenges WHERE expires_at<?', (now(),))
                db.execute('DELETE FROM rate_limits WHERE started_at<?', (now()-60,))
            print('Expired QR tokens, auth challenges and rate counters pruned; attendance/audit preserved.')
        else:
            if app.config['ENVIRONMENT'] == 'production':
                parser.error('Use the deployment WSGI server in production; the development server is disabled.')
            initialize()  # Fail before serving if an existing database needs migration.
            print(f'Development server: {app.config["ORIGIN"]}. Use test accounts for local development.')
            app.run(host=args.host, port=args.port, debug=False, use_reloader=False)


if __name__ == '__main__':
    main()
