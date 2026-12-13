"""Dry-run by default; move canonical SQLite state, never the legacy data lake."""
import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from .config import DEFAULT_DB, ROOT, utcnow
from .postgres_store import PostgresStore, TABLES, WRITE_LOCK
from .settings import get_settings, SettingsError, validate_supabase_target


def source_rows(path, table):
    uri = Path(path).resolve().as_uri()+'?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        suffix = " WHERE url LIKE 'rate:%'" if table == 'cache' else ''
        return [dict(row) for row in db.execute(f'SELECT * FROM {table}'+suffix)]


def digest_rows(rows, columns):
    encoded = [json.dumps([row[c] for c in columns], ensure_ascii=False, separators=(',', ':')) for row in rows]
    return hashlib.sha256('\n'.join(sorted(encoded)).encode()).hexdigest()


def migration_plan(source):
    source = Path(source)
    uri = source.resolve().as_uri()+'?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Source SQLite integrity check failed')
        if db.execute('SELECT count(*) FROM runs WHERE worker_owner IS NOT NULL AND lease_until>unixepoch()').fetchone()[0]:
            raise ValueError('Stop active discovery before taking the migration snapshot')
    tables = {}
    for name, info in TABLES.items():
        rows = source_rows(source, name)
        tables[name] = {'rows': len(rows), 'sha256': digest_rows(rows, info['columns'])}
    return {'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(), 'tables': tables,
            'excluded': 'Disposable HTTP cache bodies; rate cooldowns are retained',
            'legacy_tables_modified': False}


def import_pilot(source, target, *, apply=False):
    plan = migration_plan(source)
    source_sha = plan['source_sha256']
    with target.transaction() as db:
        prior = db.execute('SELECT source_sha256 FROM migration_imports WHERE source_sha256=?', (source_sha,)).fetchone()
        if prior:
            return {**plan, 'result': 'already_imported', 'applied': False}
        if any(db.execute(f'SELECT count(*) FROM {name}').fetchone()[0] for name in TABLES):
            raise ValueError('Target growth schema contains data. Refusing to merge or overwrite it.')
        if not apply:
            return {**plan, 'result': 'dry_run_target_empty', 'applied': False}
        for name, info in TABLES.items():
            columns = info['columns']
            rows = source_rows(source, name)
            with db.raw.cursor().copy(f"COPY zynd_growth.{name} ({','.join(columns)}) FROM STDIN") as copy:
                for row in rows:
                    copy.write_row(tuple(row[c] for c in columns))
            actual = [dict(row) for row in db.execute(f'SELECT * FROM {name}')]
            if digest_rows(actual, columns) != plan['tables'][name]['sha256']:
                raise ValueError('Imported data differs from the source; transaction rolled back.')
            if info['identity']:
                # The migration connection must own sequences; the runtime role need not.
                db.raw.execute(f"SELECT setval(pg_get_serial_sequence('zynd_growth.{name}','id'), greatest(coalesce((SELECT max(id) FROM zynd_growth.{name}),0),1), EXISTS(SELECT 1 FROM zynd_growth.{name}))")
        db.execute('INSERT INTO migration_imports VALUES(?,?,?)',
                   (source_sha, json.dumps(plan['tables']), utcnow()))
    return {**plan, 'result': 'import_verified', 'applied': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', default=str(DEFAULT_DB.parent/'pilot-final.sqlite3'))
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--apply-schema', action='store_true')
    parser.add_argument('--output', default=str(ROOT/'.growth/migration-plan.json'))
    args = parser.parse_args()
    import os
    settings = get_settings()
    dsn = os.environ.get('ZYND_GROWTH_MIGRATION_DATABASE_URL') or settings.get('growth', {}).get('database_url')
    try:
        if dsn:
            validate_supabase_target(settings, dsn)
        if args.apply_schema:
            if not args.apply or not dsn:
                raise SettingsError('Schema application requires --apply and a migration connection configured locally.')
            import psycopg
            from urllib.parse import urlparse
            options = {'prepare_threshold': None, 'connect_timeout': 10}
            if urlparse(dsn).hostname not in ('localhost','127.0.0.1','::1'):
                options['sslmode'] = 'require'
            with psycopg.connect(dsn, autocommit=True, **options) as conn:
                for name in ('001_postgres.sql', '002_application_role.sql'):
                    conn.execute((ROOT/'migrations/growth'/name).read_text(), prepare=False)
            print('Growth-only schema installed; no pilot import or legacy writes performed.')
            return
        result = migration_plan(args.source)
        if dsn:
            from urllib.parse import urlparse
            target = PostgresStore(dsn, require_tls=urlparse(dsn).hostname not in ('localhost','127.0.0.1','::1'))
            result = import_pilot(args.source, target, apply=args.apply)
        elif args.apply:
            raise SettingsError('A migration connection is required before applying an import.')
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(json.dumps(result, indent=2)+'\n')
        print(json.dumps(result, indent=2))
    except (SettingsError, ValueError) as exc:
        print(str(exc))
        raise SystemExit(2) from None
    except Exception:
        print('Migration failed safely. Check schema, role permissions and connection configuration; credentials are not displayed.')
        raise SystemExit(2) from None


if __name__ == '__main__':
    main()
