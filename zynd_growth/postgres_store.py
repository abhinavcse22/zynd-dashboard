"""Durable Supabase/Postgres backend, isolated from legacy public-schema data.

The small SQL adapter supports this package's existing SQLite query shapes. SQL is
always internal code; values are bound parameters, never SQL supplied by users.
"""
import json
import re
import sqlite3
from contextlib import contextmanager, closing
from pathlib import Path
from .store import Store, SCHEMA

SCHEMA_NAME = 'zynd_growth'
WRITE_LOCK = 811270116


class PersistenceError(RuntimeError):
    pass


class LeaseLost(RuntimeError):
    pass


def layout():
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript(SCHEMA)
        result = {}
        for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            columns = list(db.execute(f'PRAGMA table_info({name})'))
            result[name] = {'columns': [r[1] for r in columns],
                            'pk': [r[1] for r in sorted(columns, key=lambda r: r[5]) if r[5]],
                            'identity': 'id' in [r[1] for r in columns]}
        return result


TABLES = layout()


def translate(sql):
    """Known internal DML only; preserve bound values and quoted SQL literals."""
    sql = sql.strip().rstrip(';')
    replace = re.match(r'INSERT OR REPLACE INTO (\w+)\b', sql, re.I)
    ignore = bool(re.match(r'INSERT OR IGNORE\b', sql, re.I))
    sql = re.sub(r'INSERT OR (?:IGNORE|REPLACE)', 'INSERT', sql, flags=re.I)
    if replace:
        table = replace.group(1)
        info = TABLES[table]
        updates = ','.join(f'{c}=excluded.{c}' for c in info['columns'] if c not in info['pk'])
        sql += f" ON CONFLICT ({','.join(info['pk'])}) DO UPDATE SET {updates}"
    elif ignore:
        sql += ' ON CONFLICT DO NOTHING'
    # Numeric JSON paths used in paging predicates require a numeric SQL scalar.
    sql = re.sub(r"json_extract\(([^,]+),'\$\.(page|depth)'\)", r"(json_extract(\1,'$.\2'))::bigint", sql)
    result, quoted, i = [], None, 0
    while i < len(sql):
        char = sql[i]
        if char in ("'", '"'):
            if quoted == char and i+1 < len(sql) and sql[i+1] == char:
                result.extend([char, char]); i += 2; continue
            quoted = None if quoted == char else char if quoted is None else quoted
        result.append('%s' if char == '?' and quoted is None else '%%' if char == '%' else char)
        i += 1
    return ''.join(result)


class Row(dict):
    def __getitem__(self, key):
        return list(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


class Cursor:
    def __init__(self, cursor, returning=False):
        self.cursor, self.lastrowid = cursor, None
        self.rowcount = cursor.rowcount
        if returning:
            row = cursor.fetchone()
            self.lastrowid = row['id'] if row else None

    def fetchone(self):
        row = self.cursor.fetchone()
        return Row(row) if row is not None else None

    def fetchall(self):
        return [Row(row) for row in self.cursor.fetchall()]

    def __iter__(self):
        return (Row(row) for row in self.cursor)


class Connection:
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, args=()):
        converted = translate(sql)
        match = re.match(r'INSERT INTO (\w+)\b', converted, re.I)
        returning = bool(match and TABLES.get(match.group(1), {}).get('identity') and 'RETURNING' not in converted.upper())
        if returning:
            converted += ' RETURNING id'
        return Cursor(self.raw.execute(converted, args), returning=returning)

    def executemany(self, sql, rows):
        with self.raw.cursor() as cursor:
            cursor.executemany(translate(sql), rows)

    def close(self):
        self.raw.close()

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        try:
            self.raw.rollback() if kind else self.raw.commit()
        finally:
            self.raw.close()


class PostgresStore(Store):
    backend = 'postgres'
    cache_responses = False  # Keep large disposable API bodies out of the hosted database.

    def __init__(self, dsn, *, require_tls=True):
        self._dsn = dsn
        self.require_tls = require_tls
        self.worker_identity = None
        self.path = None
        # No automatic DDL, public-schema writes or silent local fallback on startup.
        try:
            with self.connect() as db:
                version = db.execute('SELECT version FROM schema_version WHERE singleton=1').fetchone()
                if not version or version['version'] != 1:
                    raise PersistenceError('Growth database migration version does not match this release.')
        except PersistenceError:
            raise
        except Exception:
            raise PersistenceError('Growth database unavailable or migration missing. Check its server-side configuration.') from None

    def connect(self):
        import psycopg
        from psycopg.rows import dict_row
        options = dict(connect_timeout=10, prepare_threshold=None, row_factory=dict_row,
                       application_name='zynd-growth')
        if self.require_tls:
            options['sslmode'] = 'require'
        try:
            raw = psycopg.connect(self._dsn, **options)
            raw.execute('SET LOCAL search_path TO zynd_growth, pg_catalog, extensions, public')
            raw.execute("SET LOCAL statement_timeout TO '60s'")
            return Connection(raw)
        except Exception:
            raise PersistenceError('Growth database connection failed. Credentials and connection details are not displayed.') from None

    @contextmanager
    def transaction(self):
        with self.connect() as db:
            # Serializes claiming and publishing across UI sessions, workers and redeployments.
            db.raw.execute('SELECT pg_advisory_xact_lock(%s)', (WRITE_LOCK,))
            if self.worker_identity:
                run_id, owner = self.worker_identity
                row = db.execute('SELECT worker_owner,lease_until FROM runs WHERE id=?', (run_id,)).fetchone()
                import time
                if not row or row['worker_owner'] != owner or row['lease_until'] <= time.time():
                    raise LeaseLost('Worker lease was reclaimed; stale writes were rejected.')
            yield db

    def backup(self, destination):
        """Consistent PG snapshot to a new local SQLite export, not an authoritative cache."""
        target_path = Path(destination)
        if target_path.exists():
            raise ValueError('Backup destination must be a new file')
        target = Store(target_path)
        with self.connect() as source:
            # SET LOCAL issued above starts a transaction, but no data query preceded this.
            source.raw.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            with target.transaction() as sqlite:
                for table, info in TABLES.items():
                    columns = info['columns']
                    sql = f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
                    for row in source.execute(f'SELECT * FROM {table}'):
                        sqlite.execute(sql, tuple(row[c] for c in columns))

    def prune_cache(self, max_bytes=256*1024*1024):
        # Only rate cooldowns are persisted by the cloud client.
        import time
        with self.transaction() as db:
            return db.execute('DELETE FROM cache WHERE expires_at<?', (time.time(),)).rowcount
