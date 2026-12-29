"""PostgreSQL connections, parameter binding and transaction locks.

The adapter translates qmark placeholders while callers select SQL for each
backend. Parameter values remain separate from the SQL text.
"""
import hashlib
import os
import sqlite3
import threading

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout


class Row:
    def __init__(self, names, values):
        self.names, self.values = names, values
        self.mapping = dict(zip(names, values))
    def __getitem__(self, key):
        return self.values[key] if isinstance(key, (int, slice)) else self.mapping[key]
    def keys(self):
        return self.mapping.keys()
    def __iter__(self):
        return iter(self.values)


def row_factory(cursor):
    names = [column.name for column in cursor.description] if cursor.description else []
    return lambda values: Row(names, values)


def parameters(sql):
    """Compile qmark markers outside SQL quotes/comments; never inline values."""
    result = []; quote = None; comment = None; index = 0
    while index < len(sql):
        char = sql[index]; pair = sql[index:index+2]
        if comment == 'line':
            if char == '\n': comment = None
        elif comment == 'block':
            if pair == '*/':
                result.append(pair); index += 2; comment = None; continue
        elif quote:
            if char == quote:
                if index+1 < len(sql) and sql[index+1] == quote:
                    result.append(pair); index += 2; continue
                quote = None
        elif pair in ('--', '/*'):
            comment = 'line' if pair == '--' else 'block'
            result.append(pair); index += 2; continue
        elif char in ("'", '"'):
            quote = char
        elif char == '?':
            result.append('%s'); index += 1; continue
        result.append('%%' if char == '%' else char)
        index += 1
    return ''.join(result)


class Database:
    dialect = 'postgresql'
    def __init__(self, connection, pool):
        self.connection, self.pool = connection, pool
        self.mode = None
    @property
    def in_transaction(self):
        return self.mode is not None
    def execute(self, statement, values=None):
        try:
            if values is None:
                return self.connection.execute(statement)
            return self.connection.execute(parameters(statement), values)
        except psycopg.IntegrityError as exc:
            raise sqlite3.IntegrityError('Database constraint conflict.') from exc
        except psycopg.Error as exc:
            raise sqlite3.OperationalError('Database request failed; retry safely.') from exc
    def executescript(self, script):
        return self.execute(script)
    def commit(self):
        try: self.connection.commit()
        except psycopg.Error as exc:
            raise sqlite3.OperationalError('Database commit unavailable; check submitted result before retrying.') from exc
        finally: self.mode = None
    def rollback(self):
        try: self.connection.rollback()
        finally: self.mode = None
    def close(self):
        try:
            if self.mode:
                self.rollback()
        except psycopg.Error:
            pass
        finally:
            self.pool.putconn(self.connection)


_pool_lock = threading.Lock()


def acquire(app):
    # Lazy per-process creation prevents inherited/forked libpq connections.
    with _pool_lock:
        entry = app.extensions.get('attendance_pg_pool')
        if entry is None or entry[0] != os.getpid():
            pool = ConnectionPool(app.config['DATABASE_URL'], min_size=0,
                max_size=app.config['DB_POOL_MAX'], timeout=app.config['DB_POOL_TIMEOUT'],
                max_waiting=app.config['DB_POOL_MAX_WAITING'], open=True,
                check=ConnectionPool.check_connection, max_idle=300, max_lifetime=1800,
                kwargs={'autocommit': True, 'row_factory': row_factory,
                        'connect_timeout': 5, 'application_name': 'smart-attendance',
                        'keepalives': 1, 'keepalives_idle': 30, 'keepalives_interval': 10, 'keepalives_count': 3,
                        'options': '-c search_path=' + app.config['DB_SCHEMA']
                            + ' -c statement_timeout=' + str(app.config['DB_STATEMENT_TIMEOUT_MS'])
                            + ' -c lock_timeout=' + str(app.config['DB_LOCK_TIMEOUT_MS'])})
            app.extensions['attendance_pg_pool'] = (os.getpid(), pool)
        else:
            pool = entry[1]
    try:
        return Database(pool.getconn(), pool)
    except (PoolTimeout, psycopg.Error) as exc:
        raise sqlite3.OperationalError('Database pool temporarily unavailable.') from exc


def lock(db, namespace, identifier, shared=False):
    if db.mode != 'write':
        raise RuntimeError('A PostgreSQL write transaction is required for lifecycle locks.')
    key = int.from_bytes(hashlib.sha256(f'{namespace}:{identifier}'.encode()).digest()[:8], 'big', signed=True)
    function = 'pg_advisory_xact_lock_shared' if shared else 'pg_advisory_xact_lock'
    db.execute(f'SELECT {function}(?)', (key,))


def close_pool(app):
    entry = app.extensions.pop('attendance_pg_pool', None)
    if entry and entry[0] == os.getpid(): entry[1].close()
