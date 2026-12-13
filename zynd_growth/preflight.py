"""Read-only release checks; never creates schemas or imports production data."""
import argparse
import json
from pathlib import Path
from .config import ROOT
from .settings import get_settings, secret_inventory, open_store
from .migration import migration_plan


def check(settings=None, check_database=False):
    settings = get_settings() if settings is None else settings
    inventory = secret_inventory(settings)
    result = {'configuration': inventory, 'production_writes': False,
              'live_cloud_vault_verified': False,
              'remaining_owner_checks': ['Confirm the existing Cloud app repository/branch/entrypoint and Python version.',
                                         'Verify key presence in its actual Secrets settings without sharing values.']}
    if check_database:
        if inventory['growth_database_connection']:
            try:
                store = open_store(settings, backend='postgres')
                result['database'] = {'connected': True,
                    'schema_version': store.rows('SELECT version FROM schema_version')[0]['version'],
                    'database_bytes': store.rows('SELECT pg_database_size(current_database()) bytes')[0]['bytes'],
                    'candidates': store.rows('SELECT count(*) n FROM developers')[0]['n'],
                    'qualified_in_any_run': store.rows('SELECT count(distinct github_id) n FROM run_developers WHERE score>=25')[0]['n']}
            except Exception:
                result['database'] = {'connected': False, 'reason': 'Connection/schema/permissions check failed; values are not displayed.'}
        else:
            result['database'] = {'connected': False, 'reason': 'No PostgreSQL connection configured; existing API URL/key cannot replace it.'}
    source = ROOT/'.growth/pilot-final.sqlite3'
    if source.exists():
        plan = migration_plan(source)
        result['pilot_snapshot'] = {'source_sha256': plan['source_sha256'],
                                   'tables': {name: row['rows'] for name,row in plan['tables'].items()}}
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-database',action='store_true')
    parser.add_argument('--output',default=str(ROOT/'.growth/cloud-preflight/release-check.json'))
    args=parser.parse_args()
    result=check(check_database=args.check_database)
    output=Path(args.output);output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))


if __name__=='__main__':main()
