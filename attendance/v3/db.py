from contextlib import contextmanager
from pathlib import Path
import sqlite3
import uuid

from flask import current_app, g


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
def transaction():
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
        # Recheck after acquiring the write lock: a deactivation may have
        # committed after require_user read the request's login context.
        if getattr(g, 'user', None) is not None:
            from .common import ApiError, now
            lock_resource(db, 'user', g.user['id'])
            valid = db.execute('''SELECT 1 FROM users u JOIN login_sessions s ON s.user_id=u.id
                WHERE u.id=? AND u.active=1 AND s.hash=? AND s.expires_at>?''',
                (g.user['id'], g.user['login_hash'], now())).fetchone()
            if valid is None:
                raise ApiError('Account inactive or session revoked. Sign in again if access is restored.', 401, 'AUTH_REQUIRED')
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise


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
    if 'v3_metadata' in tables and db.execute('SELECT version FROM v3_metadata').fetchone()[0] != 2:
        raise ValueError('Schema migration required. Stop the backend and run migrate-db before restarting.')
    db.executescript(Path(__file__).with_name('schema.sql').read_text(encoding='utf-8'))
    db.execute('PRAGMA journal_mode=WAL')


def migrate():
    """Upgrade an offline v3 database while preserving its records."""
    if current_app.config.get('DATABASE_URL'):
        initialize_postgres()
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
        if versions == [2]:
            return None
        if versions != [1]:
            raise ValueError('Unsupported schema version.')
        # A separate read connection snapshots committed data while this writer
        # holds the migration lock. SQLite backup includes committed WAL pages.
        backup_dir = path.parent / 'backups'
        backup_dir.mkdir(exist_ok=True)
        backup_path = backup_dir / f'{path.stem}-schema1-{uuid.uuid4().hex}.db'
        backup_path.touch(exist_ok=False)
        with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as source:
            with sqlite3.connect(backup_path) as destination:
                source.backup(destination)
                if destination.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('Backup integrity check failed; migration cancelled.')
        db.execute('ALTER TABLE class_sessions ADD COLUMN archived_at REAL')
        db.execute('ALTER TABLE auth_challenges ADD COLUMN issued_at REAL NOT NULL DEFAULT 0')
        db.execute('ALTER TABLE v3_metadata RENAME TO v3_metadata_previous')
        db.execute('CREATE TABLE v3_metadata (version INTEGER PRIMARY KEY CHECK(version=2))')
        db.execute('INSERT INTO v3_metadata VALUES(2)')
        db.execute('DROP TABLE v3_metadata_previous')
        if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise ValueError('Foreign-key check failed; migration cancelled.')
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Integrity check failed; migration cancelled.')
    return backup_path


def initialize_postgres():
    """Initialize PostgreSQL schema 2, rejecting incompatible existing tables."""
    with transaction() as db:
        lock_resource(db, 'migration', 'schema')
        tables = {r[0] for r in db.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema()")}
        if tables and 'v3_metadata' not in tables:
            raise ValueError('Refusing to initialise PostgreSQL in a non-v3 schema.')
        if 'v3_metadata' in tables:
            versions = [r[0] for r in db.execute('SELECT version FROM v3_metadata')]
            if versions != [2]: raise ValueError('Unsupported PostgreSQL schema version.')
            return
        db.executescript(Path(__file__).with_name('schema_postgres.sql').read_text(encoding='utf-8'))
