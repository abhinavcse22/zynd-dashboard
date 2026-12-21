"""Existing-app workers with durable approval flags and restart recovery."""
import json
import os
import subprocess
import sys
import time
from .config import ROOT, load_tokens, utcnow
from .settings import open_store

_recent_launches = {}


def launch_worker(store, run_id, settings, automatic=False, popen=subprocess.Popen):
    run = store.run(run_id)
    config = json.loads(run['config'])
    if automatic and (not config.get('auto_resume_approved') or run['state'] not in ('queued', 'running')):
        return False
    if store.rows('SELECT 1 FROM runs WHERE worker_owner IS NOT NULL AND lease_until>?', (time.time(),)):
        return False
    key = (store.backend, run_id)
    if _recent_launches.get(key, 0) > time.monotonic()-15:
        return False
    tokens = load_tokens(settings)
    if not automatic:
        config['auto_resume_approved'] = True  # Only an explicit authenticated Start sets this.
        with store.transaction() as db:
            db.execute("UPDATE runs SET state='queued',config=?,updated_at=? WHERE id=?",
                       (json.dumps(config), utcnow(), run_id))
    env = {**os.environ, 'GITHUB_TOKENS': ','.join(tokens),
           'GITHUB_TOKEN': tokens[0], 'ZYND_GROWTH_BACKEND': store.backend}
    command = [sys.executable, '-B', '-m', 'zynd_growth.worker', '--run', str(run_id), '--backend', store.backend]
    if store.backend == 'postgres':
        env['ZYND_GROWTH_DATABASE_URL'] = store._dsn
    else:
        command += ['--db', str(store.path)]
    log_dir = ROOT/'.growth/worker-logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    with (log_dir/f'worker-{run_id}.log').open('ab') as log:
        popen(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    _recent_launches[key] = time.monotonic()
    return True


def recover_started_jobs(settings, popen=subprocess.Popen):
    """Wake only previously approved durable jobs; never a newly created/pilot job."""
    growth = settings.get('growth', {})
    from .settings import secret_inventory
    if secret_inventory(settings)['growth_backend'] != 'postgres' or growth.get('deployment') != 'community_cloud':
        return False
    store = open_store(settings)
    rows = store.rows("SELECT id,config FROM runs WHERE state IN ('queued','running') ORDER BY id")
    for row in rows:
        if json.loads(row['config']).get('auto_resume_approved'):
            return launch_worker(store, row['id'], settings, automatic=True, popen=popen)
    return False
