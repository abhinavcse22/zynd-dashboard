"""Idempotent CLI utility to upsert local SQLite discovery data into PostgreSQL.

Usage:
    python -m zynd_growth.migrate_to_postgres
    python -m zynd_growth.migrate_to_postgres --source .growth/discovery.sqlite3 --dry-run

Reads runs, developers, run_developers, repositories, evidence, and contacts from
SQLite and upserts them into the `zynd_growth` PostgreSQL schema without duplicating
rows or touching legacy `public` schema tables.
"""
import argparse
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlparse

from .config import DEFAULT_DB
from .postgres_store import PostgresStore
from .settings import SettingsError, get_settings, validate_supabase_target
from .store import strip_nul

UPSERT_SPECS = [
    (
        'runs',
        ['id', 'state', 'config', 'created_at', 'updated_at', 'heartbeat',
         'worker_owner', 'lease_until', 'active_seconds', 'request_count',
         'cache_hits', 'duplicate_count', 'candidate_attempts', 'last_error'],
        """INSERT INTO zynd_growth.runs
           (id, state, config, created_at, updated_at, heartbeat,
            worker_owner, lease_until, active_seconds, request_count,
            cache_hits, duplicate_count, candidate_attempts, last_error)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (id) DO UPDATE SET
             state=EXCLUDED.state,
             config=EXCLUDED.config,
             updated_at=EXCLUDED.updated_at,
             heartbeat=EXCLUDED.heartbeat,
             worker_owner=EXCLUDED.worker_owner,
             lease_until=EXCLUDED.lease_until,
             active_seconds=GREATEST(zynd_growth.runs.active_seconds, EXCLUDED.active_seconds),
             request_count=GREATEST(zynd_growth.runs.request_count, EXCLUDED.request_count),
             cache_hits=GREATEST(zynd_growth.runs.cache_hits, EXCLUDED.cache_hits),
             duplicate_count=GREATEST(zynd_growth.runs.duplicate_count, EXCLUDED.duplicate_count),
             candidate_attempts=GREATEST(zynd_growth.runs.candidate_attempts, EXCLUDED.candidate_attempts),
             last_error=EXCLUDED.last_error""",
    ),
    (
        'developers',
        ['github_id', 'username', 'profile', 'discovered_at', 'enriched_at'],
        """INSERT INTO zynd_growth.developers
           (github_id, username, profile, discovered_at, enriched_at)
           VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT (github_id) DO UPDATE SET
             username=EXCLUDED.username,
             profile=COALESCE(EXCLUDED.profile, zynd_growth.developers.profile),
             enriched_at=COALESCE(EXCLUDED.enriched_at, zynd_growth.developers.enriched_at)""",
    ),
    (
        'run_developers',
        ['run_id', 'github_id', 'score', 'priority', 'assessment'],
        """INSERT INTO zynd_growth.run_developers
           (run_id, github_id, score, priority, assessment)
           VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT (run_id, github_id) DO UPDATE SET
             score=CASE WHEN EXCLUDED.score >= zynd_growth.run_developers.score THEN EXCLUDED.score ELSE zynd_growth.run_developers.score END,
             priority=CASE WHEN EXCLUDED.score >= zynd_growth.run_developers.score THEN EXCLUDED.priority ELSE zynd_growth.run_developers.priority END,
             assessment=CASE WHEN EXCLUDED.score >= zynd_growth.run_developers.score AND EXCLUDED.assessment!='{}' THEN EXCLUDED.assessment ELSE zynd_growth.run_developers.assessment END""",
    ),
    (
        'repositories',
        ['github_id', 'full_name', 'data', 'readme', 'fetched_at'],
        """INSERT INTO zynd_growth.repositories
           (github_id, full_name, data, readme, fetched_at)
           VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT (github_id) DO UPDATE SET
             full_name=EXCLUDED.full_name,
             data=EXCLUDED.data,
             readme=CASE WHEN EXCLUDED.readme!='' THEN EXCLUDED.readme ELSE zynd_growth.repositories.readme END,
             fetched_at=EXCLUDED.fetched_at""",
    ),
    (
        'evidence',
        ['run_id', 'github_id', 'repo_id', 'relationship', 'category',
         'source_url', 'activity_at', 'details'],
        """INSERT INTO zynd_growth.evidence
           (run_id, github_id, repo_id, relationship, category,
            source_url, activity_at, details)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (run_id, github_id, repo_id, relationship, category, source_url) DO NOTHING""",
    ),
    (
        'contacts',
        ['github_id', 'kind', 'value', 'source_url', 'preferences', 'observed_at'],
        """INSERT INTO zynd_growth.contacts
           (github_id, kind, value, source_url, preferences, observed_at)
           VALUES (%s,%s,%s,%s,%s,%s)
           ON CONFLICT (github_id, kind, value, source_url) DO UPDATE SET
             preferences=CASE
               WHEN zynd_growth.contacts.preferences='do not contact' OR EXCLUDED.preferences='do not contact' THEN 'do not contact'
               ELSE EXCLUDED.preferences
             END,
             observed_at=EXCLUDED.observed_at""",
    ),
]


def _read_sqlite_rows(source_path, table, columns):
    uri = Path(source_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        selected = ', '.join(columns)
        return [tuple(strip_nul(row[c]) for c in columns) for row in db.execute(f'SELECT {selected} FROM {table}')]


def _resolve_database_url(explicit_url=None, settings=None):
    settings = settings if settings is not None else get_settings()
    growth = settings.get('growth', {})
    supabase = settings.get('supabase', {})
    dsn = (
        explicit_url
        or os.environ.get('ZYND_GROWTH_DATABASE_URL')
        or os.environ.get('DATABASE_URL')
        or growth.get('database_url')
        or supabase.get('database_url')
        or supabase.get('db_url')
    )
    if not dsn:
        raise SettingsError(
            'No PostgreSQL connection string found. Set DATABASE_URL, ZYND_GROWTH_DATABASE_URL, '
            'or [growth].database_url in Streamlit secrets.'
        )
    if not explicit_url:
        validate_supabase_target(settings, dsn)
    return dsn


def migrate_sqlite_to_postgres(source_path, target_store=None, *, database_url=None, dry_run=False):
    """Idempotently upsert local SQLite discovery tables into PostgreSQL."""
    source = Path(source_path)
    if not source.exists():
        raise FileNotFoundError(f'Source SQLite database not found: {source}')

    summary = {}
    batches = []
    for table, columns, sql in UPSERT_SPECS:
        rows = _read_sqlite_rows(source, table, columns)
        summary[table] = len(rows)
        batches.append((table, sql, rows))

    if dry_run:
        return {'source': str(source), 'dry_run': True, 'rows': summary}

    if target_store is None:
        dsn = _resolve_database_url(database_url)
        host = urlparse(dsn).hostname
        target_store = PostgresStore(dsn, require_tls=host not in ('127.0.0.1', 'localhost', '::1'))

    with target_store.transaction() as db:
        with db.raw.cursor() as cursor:
            for _table, sql, rows in batches:
                if rows:
                    cursor.executemany(sql, rows)
            for seq_table in ('runs', 'evidence'):
                cursor.execute(
                    f"SELECT setval(pg_get_serial_sequence('zynd_growth.{seq_table}', 'id'), "
                    f"greatest(coalesce((SELECT max(id) FROM zynd_growth.{seq_table}), 0), 1), "
                    f"EXISTS(SELECT 1 FROM zynd_growth.{seq_table}))"
                )
    return {'source': str(source), 'dry_run': False, 'rows': summary, 'status': 'upserted'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', default=str(DEFAULT_DB), help='Path to local SQLite database')
    parser.add_argument('--database-url', default=None, help='Explicit PostgreSQL connection string override')
    parser.add_argument('--dry-run', action='store_true', help='Count source rows without writing to PostgreSQL')
    args = parser.parse_args()
    try:
        result = migrate_sqlite_to_postgres(args.source, database_url=args.database_url, dry_run=args.dry_run)
        print(json.dumps(result, indent=2))
    except (SettingsError, FileNotFoundError, ValueError) as exc:
        print(str(exc))
        raise SystemExit(2) from None
    except Exception:
        print('Migration failed safely. Verify PostgreSQL connectivity and schema; credentials are not displayed.')
        raise SystemExit(2) from None


if __name__ == '__main__':
    main()
