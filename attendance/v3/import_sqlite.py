"""Offline, transactional copy into an empty PostgreSQL schema. Source is read-only."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from .db import get_db, is_postgres, lock_resource, transaction

TABLES = (
    'users', 'programmes', 'invitations', 'credentials', 'login_sessions', 'auth_challenges', 'boundaries',
    'semesters', 'courses', 'course_offerings', 'offering_instructors', 'course_enrolments',
    'class_sessions', 'enrolments', 'windows', 'qr_tokens', 'attempts', 'checkpoints',
    'in_person_verifications', 'attendance', 'review_requests', 'audit', 'rate_limits',
)


def digest_rows(rows):
    digest = hashlib.sha256(); count = 0
    for row in rows:
        values = [value.hex() if isinstance(value, (bytes, memoryview)) else value for value in row]
        digest.update(json.dumps(values, separators=(',', ':'), ensure_ascii=True).encode() + b'\n')
        count += 1
    return count, digest.digest()


def import_sqlite(source_path):
    source_path = Path(source_path).resolve()
    if not source_path.is_file():
        raise ValueError('SQLite source does not exist.')
    destination = get_db()
    if not is_postgres(destination):
        raise ValueError('Select a PostgreSQL destination before import.')
    counts = {}
    with closing(sqlite3.connect(source_path.as_uri() + '?mode=ro', uri=True)) as source:
        source.execute('BEGIN')
        if source.execute('SELECT version FROM v3_metadata').fetchall() != [(6,)]:
            raise ValueError('Source must be v3 SQLite schema 6; migrate it offline first.')
        if source.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or source.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('Source integrity check failed.')
        with transaction() as db:
            lock_resource(db, 'migration', 'schema')
            db.execute('LOCK TABLE ' + ','.join(TABLES) + ' IN ACCESS EXCLUSIVE MODE')
            if any(db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in TABLES):
                raise ValueError('Destination must be empty. Existing PostgreSQL data was not changed.')
            deferred_user_programmes = []
            deferred_users_verify = None
            for table in TABLES:
                # Destination-defined columns constrain the source identifiers;
                # table names are fixed, not taken from an input file or request.
                metadata = list(db.execute('''SELECT column_name,data_type FROM information_schema.columns
                    WHERE table_schema=current_schema() AND table_name=? ORDER BY ordinal_position''', (table,)))
                columns = [r[0] for r in metadata]
                selection = ','.join('rowid AS sequence' if column == 'sequence' else '"' + column + '"' for column in columns)
                names = ','.join('"' + column + '"' for column in columns)
                if table == 'users' and 'programme_id' in columns:
                    pid_idx = columns.index('programme_id')
                    id_idx = columns.index('id')
                    for row in source.execute(f'SELECT {selection} FROM {table}'):
                        values = list(row)
                        if values[pid_idx] is not None:
                            deferred_user_programmes.append((values[pid_idx], values[id_idx]))
                            values[pid_idx] = None
                        db.execute(f'INSERT INTO {table}({names}) VALUES({",".join("?" for _ in columns)})', values)
                    deferred_users_verify = (metadata, columns, selection, names)
                    continue
                for row in source.execute(f'SELECT {selection} FROM {table}'):
                    db.execute(f'INSERT INTO {table}({names}) VALUES({",".join("?" for _ in columns)})', row)
                # Stable sorted comparisons include public-key bytes and all
                # existing lifecycle fields. Only aggregate counts are returned.
                source_order = ','.join('"' + column + '" COLLATE BINARY' for column in columns)
                target_order = ','.join('"' + row[0] + '"' + (' COLLATE "C"' if row[1] == 'text' else '') + ' ASC NULLS FIRST' for row in metadata)
                expected = digest_rows(source.execute(f'SELECT {selection} FROM {table} ORDER BY {source_order}'))
                actual = digest_rows(db.execute(f'SELECT {names} FROM {table} ORDER BY {target_order}'))
                if actual != expected:
                    raise ValueError(f'Imported data verification failed for {table}; destination rolled back.')
                counts[table] = actual[0]
                if table == 'programmes' and deferred_users_verify is not None:
                    for programme_id, user_id in deferred_user_programmes:
                        db.execute('UPDATE users SET programme_id=? WHERE id=?', (programme_id, user_id))
                    u_meta, u_cols, u_sel, u_names = deferred_users_verify
                    u_src_order = ','.join('"' + col + '" COLLATE BINARY' for col in u_cols)
                    u_tgt_order = ','.join('"' + r[0] + '"' + (' COLLATE "C"' if r[1] == 'text' else '') + ' ASC NULLS FIRST' for r in u_meta)
                    u_expected = digest_rows(source.execute(f'SELECT {u_sel} FROM users ORDER BY {u_src_order}'))
                    u_actual = digest_rows(db.execute(f'SELECT {u_names} FROM users ORDER BY {u_tgt_order}'))
                    if u_actual != u_expected:
                        raise ValueError('Imported data verification failed for users; destination rolled back.')
                    counts['users'] = u_actual[0]
                    deferred_users_verify = None
            for table, column in (('audit', 'id'), ('boundaries', 'sequence'), ('windows', 'sequence')):
                db.execute(f"SELECT setval(pg_get_serial_sequence('{table}','{column}'), COALESCE(MAX({column}),1), MAX({column}) IS NOT NULL) FROM {table}")
    return counts
