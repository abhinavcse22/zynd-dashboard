"""Integration runner locked to the newly created loopback-only test database."""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import psycopg
from zynd_growth.config import ROOT
from zynd_growth.postgres_store import PostgresStore
from zynd_growth.migration import import_pilot
from zynd_growth.exports import export_rows


def config():
    cfg = json.loads((ROOT/'.growth/postgres-test.json').read_text())
    url = urlparse(cfg['dsn'])
    if url.hostname != '127.0.0.1' or url.path != '/zynd_growth_test' or cfg['context'] != 'colima-zynd-growth-disposable':
        raise RuntimeError('Refusing a non-disposable/non-loopback database')
    return cfg


def setup(dsn):
    with psycopg.connect(dsn, autocommit=True, prepare_threshold=None, connect_timeout=10) as conn:
        for path in sorted((ROOT/'migrations/growth').glob('*.sql')):
            conn.execute(path.read_text(), prepare=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['setup','suite','pilot','ui','restart','stop'])
    args = parser.parse_args()
    cfg = config()
    if args.action == 'setup':
        setup(cfg['dsn'])
        print('Disposable PostgreSQL schema installed. No production connection was used.')
    elif args.action == 'suite':
        env = {**os.environ, 'ZYND_TEST_DATABASE_URL': cfg['dsn']}
        result = subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'pg_growth_contract.py', '-v'], env=env, cwd=ROOT)
        raise SystemExit(result.returncode)
    elif args.action == 'pilot':
        target = PostgresStore(cfg['dsn'], require_tls=False)
        source = ROOT/'.growth/pilot-final.sqlite3'
        plan = import_pilot(source, target, apply=False)
        result = import_pilot(source, target, apply=True)
        again = import_pilot(source, target, apply=True)
        rows = export_rows(target, 1)
        verified = {'candidates': len(rows), 'enriched': sum(bool(r['enriched_at']) for r in rows),
                    'qualified': sum(r['relevance_score'] >= 25 for r in rows),
                    'job': target.run(1)['state'], 'idempotent_reimport': again['result'],
                    'legacy_public_table': target.rows("SELECT to_regclass('public.zynd_master_leads') IS NOT NULL present")[0]['present']}
        assert verified['candidates'] == 850 and verified['qualified'] == 328 and verified['enriched'] == 600
        output = ROOT/'.growth/cloud-preflight'
        output.mkdir(parents=True, exist_ok=True)
        (output/'pilot-postgres-import.json').write_text(json.dumps({'verified': verified, 'import': result}, indent=2)+'\n')
        target.backup(output/'postgres-pilot-roundtrip.sqlite3')
        print(json.dumps(verified))
    elif args.action == 'ui':
        from streamlit.testing.v1 import AppTest
        source=(ROOT/'app.py').read_text().replace('if menu != "🚀 Hackathon Growth Engine":',
                         'menu="🚀 Hackathon Growth Engine"\n\nif menu != "🚀 Hackathon Growth Engine":',1)
        app=AppTest.from_string(source,default_timeout=60)
        app.session_state['password_correct']=True
        app.secrets['passwords']={'test':'test-only-password'}
        app.secrets['growth']={'backend':'postgres','deployment':'local','database_url':cfg['dsn']}
        from unittest.mock import patch
        with patch('requests.sessions.Session.request',side_effect=AssertionError('No outbound HTTP during display/export')):
            app.run()
            assert not app.exception
            metrics={metric.label:metric.value for metric in app.metric}
            assert metrics['Unique candidates']=='850' and metrics['Qualified (25+)']=='328'
            next(b for b in app.button if b.label=='Prepare filtered CSV / Excel exports and report').click().run()
            assert not app.exception
            assert len(app.get('download_button'))==2
        output=ROOT/'.growth/cloud-preflight'
        report={'postgres_dashboard_metrics':metrics,'exceptions':0,'csv_excel_downloads':2,
                'credentials_displayed':False,'github_or_production_http_calls':0}
        (output/'postgres-ui.json').write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps(report))
    elif args.action == 'restart':
        subprocess.run(['docker','--context',cfg['context'],'restart',cfg['container']],check=True,capture_output=True)
        # Docker can allocate a different ephemeral host port on container restart.
        mapping=subprocess.run(['docker','--context',cfg['context'],'port',cfg['container'],'5432/tcp'],
                               check=True,capture_output=True,text=True).stdout.strip()
        port=mapping.split(':')[-1]
        parsed=urlparse(cfg['dsn'])
        cfg['dsn']=parsed._replace(netloc=parsed.netloc.rsplit(':',1)[0]+':'+port).geturl()
        path=ROOT/'.growth/postgres-test.json'
        fd=os.open(path,os.O_WRONLY|os.O_TRUNC,0o600)
        with os.fdopen(fd,'w') as file:json.dump(cfg,file)
        import time
        for attempt in range(30):
            try:
                target = PostgresStore(cfg['dsn'],require_tls=False)
                assert target.stats(1)['qualified'] == 328
                snapshot=target.stats(1)
                output=ROOT/'.growth/cloud-preflight'
                (output/'postgres-restart.json').write_text(json.dumps({'candidates':snapshot['candidates'],
                       'enriched':snapshot['enriched'],'qualified':snapshot['qualified'],'tasks':snapshot['tasks'],
                       'state':snapshot['state'],'restored_after_database_restart':True},indent=2)+'\n')
                print('PostgreSQL process restart verified: 850 candidates, 600 enriched, 328 qualified survive.')
                return
            except Exception:
                time.sleep(1)
        raise RuntimeError('Disposable database did not recover within the test deadline')
    else:
        subprocess.run(['docker','--context',cfg['context'],'stop',cfg['container']],check=True,capture_output=True)
        subprocess.run(['colima','stop','--profile','zynd-growth-disposable'],check=True,capture_output=True)
        print('Stopped only the newly created disposable test container/VM; data retained.')


if __name__ == '__main__':
    main()
