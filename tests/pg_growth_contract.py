"""Explicit disposable-Postgres suite; excluded from normal test*.py discovery."""
import json
import os
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch, Mock
from urllib.parse import urlparse
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from zynd_growth.config import ROOT
from zynd_growth.store import Store
from zynd_growth.postgres_store import PostgresStore, LeaseLost, TABLES
from zynd_growth.worker import Worker, default_config
from zynd_growth.migration import import_pilot, digest_rows
from zynd_growth.exports import export_rows
from zynd_growth.github_client import GitHubClient, Deferred
from zynd_growth import runtime
from test_growth import FakeGitHub, USER, REPO, FakeSession, FakeResponse


@unittest.skipUnless(os.environ.get('ZYND_TEST_DATABASE_URL'), 'Requires the explicit disposable database runner')
class PostgresContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin_dsn = os.environ['ZYND_TEST_DATABASE_URL']
        url = urlparse(cls.admin_dsn)
        if url.hostname != '127.0.0.1' or url.path != '/zynd_growth_test':
            raise RuntimeError('Not a disposable local database')
        cls.database = 'zynd_growth_contract_'+uuid.uuid4().hex[:10]
        with psycopg.connect(cls.admin_dsn,autocommit=True) as db:
            db.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(cls.database)))
        cls.dsn = make_conninfo(cls.admin_dsn, dbname=cls.database)
        with psycopg.connect(cls.dsn,autocommit=True) as db:
            for path in sorted((ROOT/'migrations/growth').glob('*.sql')):
                db.execute(path.read_text(),prepare=False)
            db.execute('CREATE TABLE public.zynd_master_leads(id integer PRIMARY KEY, sentinel text)')
            db.execute("INSERT INTO public.zynd_master_leads VALUES(1,'legacy-untouched')")

    def setUp(self):
        with psycopg.connect(self.dsn,autocommit=True) as db:
            names = [sql.Identifier('zynd_growth', name) for name in [*TABLES, 'migration_imports']]
            db.execute(sql.SQL('TRUNCATE {} RESTART IDENTITY').format(sql.SQL(',').join(names)))
        self.store = PostgresStore(self.dsn, require_tls=False)
        runtime._recent_launches.clear()

    def make_run(self, store=None):
        store = store or self.store
        return store.create_run(default_config(target_profiles=10, stargazer_repositories=0),
                   [{'query':'agent','category':'hackathon','start':'2026-01-01','end':'2026-12-12'}])

    def complete(self):
        run_id = self.make_run()
        Worker(self.store,run_id,FakeGitHub()).run()
        return run_id

    def test_full_discovery_and_export_contract(self):
        run_id = self.complete()
        stats = self.store.stats(run_id)
        self.assertEqual((stats['candidates'],stats['enriched'],stats['qualified']), (1,1,1))
        row = export_rows(self.store,run_id)[0]
        self.assertEqual(row['relevance_score'],100)
        self.assertEqual(row['registration_status'],'unknown')
        self.assertEqual(row['newsletter_subscription_status'],'unknown')
        self.assertEqual(self.store.rows("SELECT sentinel FROM public.zynd_master_leads")[0]['sentinel'],'legacy-untouched')

    def test_global_identity_and_case_insensitive_usernames(self):
        run_id = self.complete()
        other = self.make_run()
        with self.store.transaction() as db:
            self.store.add_candidate(db,other,{**USER,'login':'BUILDER'},REPO,'owner','agents',REPO['html_url'])
        self.assertEqual(self.store.rows('SELECT count(*) n FROM developers')[0]['n'],1)
        self.assertEqual(self.store.rows('SELECT count(*) n FROM developers WHERE username=?',('builder',))[0]['n'],1)

    def test_crash_before_checkpoint_rolls_back(self):
        run_id = self.make_run()
        worker = Worker(self.store,run_id,FakeGitHub())
        original = worker.save_search
        def failure(db,p,data):
            original(db,p,data)
            raise RuntimeError('Injected interrupted save')
        worker.save_search = failure
        worker.run(max_steps=1)
        self.assertEqual(self.store.rows("SELECT count(*) n FROM tasks WHERE kind='repository'")[0]['n'],0)
        fresh = PostgresStore(self.dsn, require_tls=False)
        with fresh.transaction() as db:
            db.execute('UPDATE tasks SET available_at=0')
        Worker(fresh,run_id,FakeGitHub()).run()
        self.assertEqual(fresh.stats(run_id)['qualified'],1)

    def test_redeploy_has_no_local_sqlite_dependency(self):
        run_id = self.make_run()
        Worker(self.store,run_id,FakeGitHub()).run(max_steps=1)
        fresh = PostgresStore(self.dsn, require_tls=False)
        self.assertIsNone(fresh.path)
        Worker(fresh,run_id,FakeGitHub()).run()
        self.assertEqual(fresh.stats(run_id)['state'],'completed')
        self.assertEqual(fresh.stats(run_id)['enriched'],1)

    def test_stale_worker_cannot_publish_after_reclaim(self):
        run_id = self.make_run()
        first = Worker(self.store,run_id,FakeGitHub())
        self.assertTrue(first.acquire())
        fresh = PostgresStore(self.dsn, require_tls=False)
        with fresh.transaction() as db:
            db.execute('UPDATE runs SET lease_until=0 WHERE id=?',(run_id,))
        second = Worker(fresh,run_id,FakeGitHub())
        self.assertTrue(second.acquire())
        with self.assertRaises(LeaseLost):
            with self.store.transaction() as db:
                db.execute("UPDATE runs SET state='completed'")
        self.assertEqual(fresh.run(run_id)['worker_owner'],second.owner)

    def test_concurrent_workers_claim_only_once(self):
        run_id = self.make_run()
        barrier = threading.Barrier(2)
        results=[]
        def claim():
            store=PostgresStore(self.dsn,require_tls=False)
            worker=Worker(store,run_id,FakeGitHub())
            barrier.wait()
            results.append(worker.acquire())
        threads=[threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(timeout=15)
        self.assertEqual(sorted(results),[False,True])

    def test_rate_cooldown_survives_new_process_store(self):
        run_id=self.make_run()
        client=GitHubClient('fake-test-token',self.store,run_id,interval=0,
                            session=FakeSession([FakeResponse(429,headers={'Retry-After':'60'})]))
        with self.assertRaises(Deferred):client.get('/users/builder')
        fresh=PostgresStore(self.dsn,require_tls=False)
        session=FakeSession([])
        other=GitHubClient('fake-test-token',fresh,run_id,interval=0,session=session)
        with self.assertRaises(Deferred):other.get('/users/other')
        self.assertFalse(session.calls)
        self.assertEqual(fresh.rows('SELECT count(*) n FROM cache')[0]['n'],1)

    def test_snapshot_export_roundtrips_to_sqlite(self):
        run_id=self.complete()
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'roundtrip.sqlite3'
            self.store.backup(path)
            saved=Store(path)
            self.assertEqual(saved.stats(run_id)['qualified'],1)
            self.assertEqual(export_rows(saved,run_id)[0]['github_id'],USER['id'])

    def test_migration_dry_run_and_idempotent_apply(self):
        with tempfile.TemporaryDirectory() as directory:
            source=Store(Path(directory)/'source.db')
            run_id=self.make_run(source)
            Worker(source,run_id,FakeGitHub()).run()
            dry=import_pilot(source.path,self.store,apply=False)
            self.assertFalse(dry['applied'])
            self.assertEqual(self.store.rows('SELECT count(*) n FROM developers')[0]['n'],0)
            applied=import_pilot(source.path,self.store,apply=True)
            self.assertTrue(applied['applied'])
            self.assertEqual(self.store.stats(run_id)['qualified'],1)
            self.assertEqual(import_pilot(source.path,self.store,apply=True)['result'],'already_imported')

    def test_migration_failure_is_atomic(self):
        with tempfile.TemporaryDirectory() as directory:
            source=Store(Path(directory)/'source.db');self.make_run(source)
            count=[0]
            def corrupted(rows,columns):
                count[0]+=1
                return 'different' if count[0]>len(TABLES) else digest_rows(rows,columns)
            with patch('zynd_growth.migration.digest_rows',side_effect=corrupted):
                with self.assertRaises(ValueError):import_pilot(source.path,self.store,apply=True)
            self.assertEqual(self.store.rows('SELECT count(*) n FROM runs')[0]['n'],0)

    def test_runtime_role_cannot_read_legacy_or_create_tables(self):
        run_id=self.complete()
        with psycopg.connect(self.dsn) as db:
            db.execute('SET ROLE zynd_growth_app')
            self.assertEqual(db.execute('SELECT count(*) FROM zynd_growth.developers').fetchone()[0],1)
            self.assertFalse(db.execute("SELECT has_table_privilege(current_user,'public.zynd_master_leads','SELECT')").fetchone()[0])
            self.assertFalse(db.execute("SELECT has_schema_privilege(current_user,'public','CREATE')").fetchone()[0])
            self.assertTrue(db.execute("SELECT has_table_privilege(current_user,'zynd_growth.tasks','UPDATE')").fetchone()[0])

    def test_only_explicitly_approved_jobs_auto_resume(self):
        run_id=self.make_run()
        settings={'growth':{'backend':'postgres','deployment':'community_cloud'},'github':{'tokens':['fake-test-token']}}
        spawn=Mock()
        with patch('zynd_growth.runtime.open_store',return_value=self.store):
            self.assertFalse(runtime.recover_started_jobs(settings,popen=spawn))
            config=json.loads(self.store.run(run_id)['config']);config['auto_resume_approved']=True
            with self.store.transaction() as db:
                db.execute('UPDATE runs SET config=? WHERE id=?',(json.dumps(config),run_id))
            self.assertTrue(runtime.recover_started_jobs(settings,popen=spawn))
        command=spawn.call_args.args[0]
        self.assertNotIn(self.dsn,' '.join(command))
        self.assertEqual(spawn.call_args.kwargs['env']['ZYND_GROWTH_DATABASE_URL'],self.dsn)


if __name__=='__main__':unittest.main()
