"""Start only an isolated local test database; do not print its credential."""
import json
import os
import secrets
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT/'.growth/postgres-test.json'
CONTEXT = 'colima-zynd-growth-disposable'


def docker(*args, **kwargs):
    return subprocess.run(['docker', '--context', CONTEXT, *args], check=True,
                          capture_output=True, text=True, **kwargs).stdout.strip()


if __name__ == '__main__':
    if STATE.exists():
        print('Test database configuration already exists; not replacing it.')
        raise SystemExit(0)
    password = secrets.token_urlsafe(32)
    name = 'zynd-growth-test-'+secrets.token_hex(4)
    docker('run', '--detach', '--name', name, '--label', 'zynd.growth.disposable=true',
           '-p', '127.0.0.1::5432', '-e', 'POSTGRES_PASSWORD', '-e', 'POSTGRES_DB=zynd_growth_test',
           'postgres:17-bookworm', env={**os.environ, 'POSTGRES_PASSWORD': password})
    port = docker('port', name, '5432/tcp').split(':')[-1]
    settings = {'context': CONTEXT, 'container': name,
                'dsn': f'postgresql://postgres:{password}@127.0.0.1:{port}/zynd_growth_test'}
    STATE.parent.mkdir(exist_ok=True)
    fd = os.open(STATE, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(settings, f)
    print('Created isolated PostgreSQL test container. Credential saved only to an ignored owner-only file.')
