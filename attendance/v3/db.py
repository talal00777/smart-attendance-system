from contextlib import contextmanager
from pathlib import Path
import sqlite3
import uuid

from flask import current_app, g

SCHEMA_VERSION = 6


def get_db():
    if 'v3_db' not in g:
        if current_app.config.get('DATABASE_URL'):
            from .postgres import acquire
            g.v3_db = acquire(current_app._get_current_object())
            return g.v3_db
        db = sqlite3.connect(current_app.config['V3_DATABASE'], timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        g.v3_db = db
    return g.v3_db


def is_postgres(db=None):
    return getattr(db if db is not None else get_db(), 'dialect', None) == 'postgresql'


def dialect_sql(sqlite, postgres):
    return postgres if is_postgres() else sqlite


def lock_resource(db, namespace, identifier, shared=False):
    if is_postgres(db):
        from .postgres import lock
        lock(db, namespace, identifier, shared)


def close_db(_error=None):
    db = g.pop('v3_db', None)
    if db is not None:
        db.close()


@contextmanager
def read_snapshot():
    """Consistent dashboard reads without reserving SQLite's only writer."""
    db = get_db()
    if is_postgres(db):
        db.execute('BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY')
        db.mode = 'read'
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback(); raise
        return
    db.execute('PRAGMA query_only=ON')
    try:
        db.execute('BEGIN')
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.execute('PRAGMA query_only=OFF')


@contextmanager
def transaction(extra_users=()):
    db = get_db()
    if is_postgres(db):
        db.execute('BEGIN ISOLATION LEVEL READ COMMITTED')
        db.mode = 'write'
    else:
        db.execute('BEGIN IMMEDIATE')
    try:
        if is_postgres(db):
            db.execute("SELECT set_config('lock_timeout', ?, true)", (str(current_app.config['DB_LOCK_TIMEOUT_MS']),))
            db.execute("SELECT set_config('statement_timeout', ?, true)", (str(current_app.config['DB_STATEMENT_TIMEOUT_MS']),))
        # Lock all involved user accounts in canonical ID order to prevent AB-BA
        # deadlocks, then recheck the caller's active login context.
        user_ids = {uid for uid in extra_users if uid}
        if getattr(g, 'user', None) is not None:
            user_ids.add(g.user['id'])
        for uid in sorted(user_ids):
            lock_resource(db, 'user', uid)
        if getattr(g, 'user', None) is not None:
            from .common import ApiError, now
            valid = db.execute('''SELECT 1 FROM users u JOIN login_sessions s ON s.user_id=u.id
                WHERE u.id=? AND u.active=1 AND s.hash=? AND s.expires_at>?
                  AND (s.credential_id IS NULL OR EXISTS(
                      SELECT 1 FROM credentials c WHERE c.id=s.credential_id AND c.user_id=u.id AND c.revoked=0))''',
                (g.user['id'], g.user['login_hash'], now())).fetchone()
            if valid is None:
                raise ApiError('Account inactive or session revoked. Sign in again if access is restored.', 401, 'AUTH_REQUIRED')
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise


def ensure_performance_indexes(db):
    for statement in (
        'CREATE INDEX IF NOT EXISTS attempt_window ON attempts(window_id,status)',
        'CREATE INDEX IF NOT EXISTS review_session_open ON review_requests(session_id,open)',
        'CREATE INDEX IF NOT EXISTS qr_expires ON qr_tokens(expires_at)',
        'CREATE INDEX IF NOT EXISTS challenge_expires ON auth_challenges(expires_at)',
        'CREATE INDEX IF NOT EXISTS rate_started ON rate_limits(started_at)',
        'CREATE INDEX IF NOT EXISTS boundary_zone_order ON boundaries(zone_key,created_at DESC)',
        'CREATE INDEX IF NOT EXISTS login_credential ON login_sessions(user_id,credential_id,expires_at)',
        'CREATE INDEX IF NOT EXISTS programme_level_code ON programmes(level,code,id)',
        'CREATE INDEX IF NOT EXISTS course_programme ON courses(programme_id,code,id)',
        'CREATE INDEX IF NOT EXISTS user_programme_role ON users(role,programme_id,active,name,id)',
    ):
        db.execute(statement)


def initialize():
    if current_app.config.get('DATABASE_URL'):
        initialize_postgres()
        return
    path = Path(current_app.config['V3_DATABASE'])
    path.parent.mkdir(parents=True, exist_ok=True)
    db = get_db()
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if tables and 'v3_metadata' not in tables:
        raise ValueError('Refusing to initialise v3 in a non-v3 database. Select a separate empty database.')
    if 'v3_metadata' in tables and db.execute('SELECT version FROM v3_metadata').fetchone()[0] != SCHEMA_VERSION:
        raise ValueError('Schema migration required. Stop the backend and run migrate-db before restarting.')
    db.executescript(Path(__file__).with_name('schema.sql').read_text(encoding='utf-8'))
    db.execute('PRAGMA journal_mode=WAL')


def add_course_schema(db):
    # Execute statements individually so SQLite keeps DDL in the migration transaction.
    script = Path(__file__).with_name('schema_courses.sql').read_text(encoding='utf-8')
    for statement in script.split(';'):
        if statement.strip():
            db.execute(statement)
    db.execute('ALTER TABLE class_sessions ADD COLUMN offering_id TEXT REFERENCES course_offerings(id)')
    db.execute('ALTER TABLE class_sessions ADD COLUMN held_on TEXT')
    db.execute('CREATE INDEX IF NOT EXISTS session_offering ON class_sessions(offering_id,held_on,id)')


def add_pilot_schema(db):
    """Apply additive Schema 4 pilot extensions cleanly for both SQLite and PostgreSQL."""
    script = Path(__file__).with_name('schema_pilot.sql').read_text(encoding='utf-8')
    for statement in script.split(';'):
        if statement.strip():
            db.execute(statement)
    db.execute("ALTER TABLE invitations ADD COLUMN purpose TEXT NOT NULL DEFAULT 'initial' CHECK(purpose IN ('initial','recovery','additional_device'))")
    db.execute("ALTER TABLE credentials ADD COLUMN label TEXT NOT NULL DEFAULT ''")
    db.execute('ALTER TABLE credentials ADD COLUMN last_used_at DOUBLE PRECISION')
    db.execute('ALTER TABLE credentials ADD COLUMN revoked_at DOUBLE PRECISION')
    db.execute('ALTER TABLE credentials ADD COLUMN revoked_by TEXT REFERENCES users(id)')
    db.execute("ALTER TABLE boundaries ADD COLUMN zone_key TEXT NOT NULL DEFAULT 'campus'")
    db.execute("ALTER TABLE boundaries ADD COLUMN shape TEXT NOT NULL DEFAULT 'circle' CHECK(shape IN ('circle','polygon'))")
    db.execute('ALTER TABLE boundaries ADD COLUMN polygon_json TEXT')
    db.execute('ALTER TABLE boundaries ADD COLUMN active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))')
    db.execute("ALTER TABLE course_offerings ADD COLUMN boundary_zone TEXT NOT NULL DEFAULT 'campus'")
    db.execute('ALTER TABLE class_sessions ADD COLUMN boundary_zone TEXT')


def add_session_credential_schema(db):
    """Apply additive Schema 5 login_sessions.credential_id binding for SQLite and PostgreSQL."""
    db.execute('ALTER TABLE login_sessions ADD COLUMN credential_id TEXT REFERENCES credentials(id)')
    db.execute('CREATE INDEX IF NOT EXISTS login_credential ON login_sessions(user_id,credential_id,expires_at)')


def add_programme_schema(db):
    """Apply additive Schema 6 programmes, levels, and scoped enrolment columns for SQLite and PostgreSQL."""
    script = Path(__file__).with_name('schema_programmes.sql').read_text(encoding='utf-8')
    for statement in script.split(';'):
        if statement.strip():
            db.execute(statement)
    db.execute('ALTER TABLE users ADD COLUMN programme_id TEXT REFERENCES programmes(id)')
    db.execute('ALTER TABLE courses ADD COLUMN programme_id TEXT REFERENCES programmes(id)')
    db.execute('ALTER TABLE course_enrolments ADD COLUMN cross_programme INTEGER NOT NULL DEFAULT 0 CHECK(cross_programme IN (0,1))')
    ensure_performance_indexes(db)


def migrate():
    """Upgrade an offline v3 database to Schema 6 while preserving all records."""
    if current_app.config.get('DATABASE_URL'):
        migrate_postgres()
        return None
    path = Path(current_app.config['V3_DATABASE']).resolve()
    if not path.is_file():
        raise ValueError('Database does not exist. Use init-db for a new database.')
    db = get_db()
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'v3_metadata' not in tables:
        raise ValueError('Refusing to migrate a non-v3 database.')
    backup_path = None
    with transaction():
        versions = [row[0] for row in db.execute('SELECT version FROM v3_metadata')]
        if versions == [SCHEMA_VERSION]:
            return None
        if versions not in ([1], [2], [3], [4], [5]):
            raise ValueError('Unsupported schema version.')
        # A separate read connection snapshots committed data while this writer
        # holds the migration lock. SQLite backup includes committed WAL pages.
        backup_dir = path.parent / 'backups'
        backup_dir.mkdir(exist_ok=True)
        backup_path = backup_dir / f'{path.stem}-schema{versions[0]}-{uuid.uuid4().hex}.db'
        backup_path.touch(exist_ok=False)
        with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as source:
            with sqlite3.connect(backup_path) as destination:
                source.backup(destination)
                if destination.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('Backup integrity check failed; migration cancelled.')
        version = versions[0]
        if version == 1:
            db.execute('ALTER TABLE class_sessions ADD COLUMN archived_at REAL')
            db.execute('ALTER TABLE auth_challenges ADD COLUMN issued_at REAL NOT NULL DEFAULT 0')
        if version <= 2:
            add_course_schema(db)
        if version <= 3:
            add_pilot_schema(db)
        if version <= 4:
            add_session_credential_schema(db)
        if version <= 5:
            add_programme_schema(db)
        db.execute('ALTER TABLE v3_metadata RENAME TO v3_metadata_previous')
        db.execute(f'CREATE TABLE v3_metadata (version INTEGER PRIMARY KEY CHECK(version={SCHEMA_VERSION}))')
        db.execute('INSERT INTO v3_metadata VALUES(?)', (SCHEMA_VERSION,))
        db.execute('DROP TABLE v3_metadata_previous')
        if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise ValueError('Foreign-key check failed; migration cancelled.')
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Integrity check failed; migration cancelled.')
    return backup_path


def initialize_postgres():
    """Initialize PostgreSQL schema 6, rejecting incompatible existing tables."""
    with transaction() as db:
        lock_resource(db, 'migration', 'schema')
        tables = {r[0] for r in db.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema()")}
        if tables and 'v3_metadata' not in tables:
            raise ValueError('Refusing to initialise PostgreSQL in a non-v3 schema.')
        if 'v3_metadata' in tables:
            versions = [r[0] for r in db.execute('SELECT version FROM v3_metadata')]
            if versions != [SCHEMA_VERSION]:
                raise ValueError('Schema migration required. Stop the backend and run migrate-db before restarting.')
            ensure_performance_indexes(db)
            return
        db.executescript(Path(__file__).with_name('schema_postgres.sql').read_text(encoding='utf-8'))


def migrate_postgres():
    with transaction() as db:
        lock_resource(db, 'migration', 'schema')
        versions = [row[0] for row in db.execute('SELECT version FROM v3_metadata')]
        if versions == [SCHEMA_VERSION]:
            return
        if versions not in ([2], [3], [4], [5]):
            raise ValueError('Unsupported PostgreSQL schema version.')
        version = versions[0]
        db.execute('LOCK TABLE class_sessions, boundaries, credentials, invitations, login_sessions, users IN ACCESS EXCLUSIVE MODE')
        if version <= 2:
            add_course_schema(db)
        if version <= 3:
            add_pilot_schema(db)
        if version <= 4:
            add_session_credential_schema(db)
        if version <= 5:
            db.execute('LOCK TABLE courses, course_enrolments IN ACCESS EXCLUSIVE MODE')
            add_programme_schema(db)
        db.execute('ALTER TABLE v3_metadata RENAME TO v3_metadata_previous')
        db.execute(f'CREATE TABLE v3_metadata (version INTEGER PRIMARY KEY CHECK(version={SCHEMA_VERSION}))')
        db.execute('INSERT INTO v3_metadata VALUES(?)', (SCHEMA_VERSION,))
        db.execute('DROP TABLE v3_metadata_previous')
