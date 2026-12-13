import base64
import io
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch
import requests
from zynd_growth.store import Store
from zynd_growth.worker import Worker, default_config
from zynd_growth.github_client import GitHubClient, Deferred, BudgetReached, APIError
from zynd_growth.queries import split_window
from zynd_growth.scoring import assess, geography
from zynd_growth.exports import csv_bytes, excel_bytes, export_rows, pilot_report
from zynd_growth.tracking import import_tracking_rows, import_legacy_rows


NOW = datetime.now(timezone.utc)
RECENT = (NOW-timedelta(days=5)).isoformat()
USER = {'id': 17, 'login': 'builder', 'type': 'User', 'html_url': 'https://github.com/builder',
        'name': 'Builder', 'bio': 'Student building agents', 'location': 'Delhi, India',
        'email': 'builder@example.org', 'blog': 'https://example.org'}
REPO = {'id': 81, 'full_name': 'builder/sales-agent', 'name': 'sales-agent',
        'description': 'AI agent for sales automation hackathon', 'topics': ['langgraph'],
        'html_url': 'https://github.com/builder/sales-agent', 'owner': USER,
        'created_at': RECENT, 'pushed_at': RECENT, 'language': 'Python',
        'fork': False, 'archived': False, 'stargazers_count': 0}
README = 'Hackathon project. Submission https://devpost.com/software/sales-agent'


class FakeResponse:
    def __init__(self, status=200, data=None, headers=None, text=''):
        self.status_code, self.data = status, data
        self.headers, self.text = headers or {}, text

    def json(self):
        return self.data


class FakeSession:
    def __init__(self, responses):
        self.responses, self.calls = iter(responses), []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        return result


class FakeGitHub:
    def get(self, path, params=None, **kwargs):
        if path == '/search/repositories':
            return {'total_count': 1, 'items': [REPO]}
        if path.endswith('/commits'):
            return [{'author': USER, 'sha': 'abc', 'html_url': REPO['html_url']+'/commit/abc',
                     'commit': {'author': {'date': RECENT, 'email': 'metadata-only@example.net'}}}]
        if path == '/users/builder':
            return USER
        if path.endswith('/repos'):
            return [REPO]
        raise AssertionError(path)

    def readme(self, repo):
        return README


class GrowthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name)/'test.db')
        self.run_id = self.store.create_run(default_config(target_profiles=10, stargazer_repositories=0),
                                             [{'query': 'agent', 'category': 'hackathon', 'start': '2026-01-01', 'end': '2026-12-12'}])

    def tearDown(self):
        self.tmp.cleanup()

    def complete(self):
        Worker(self.store, self.run_id, FakeGitHub()).run()

    def test_pipeline_and_separate_tracking(self):
        self.complete()
        stats = self.store.stats(self.run_id)
        self.assertEqual((stats['state'], stats['candidates'], stats['enriched'], stats['qualified']), ('completed', 1, 1, 1))
        row = export_rows(self.store, self.run_id)[0]
        self.assertEqual(row['relevance_score'], 100)
        self.assertEqual(row['country'], 'India')
        self.assertEqual(row['newsletter_subscription_status'], 'unknown')
        self.assertEqual(row['registration_status'], 'unknown')
        self.assertEqual(row['outreach_eligibility'], 'review_required')
        self.assertNotIn('metadata-only', row['public_contact_email'])

    def test_replay_global_identity_and_new_run_rescore(self):
        self.complete()
        other = self.store.create_run(default_config(target_profiles=10, stargazer_repositories=0), [])
        worker = Worker(self.store, other, FakeGitHub())
        with self.store.transaction() as db:
            for _ in range(3):
                self.store.add_candidate(db, other, USER, REPO, 'owner', 'agents', REPO['html_url'])
        self.assertEqual(self.store.stats(other)['enriched'], 0)
        worker.run()
        self.assertEqual(len(self.store.rows('SELECT * FROM developers')), 1)
        self.assertEqual(self.store.stats(other)['candidates'], 1)
        self.assertEqual(self.store.stats(other)['duplicate_count'], 2+1)  # includes own-project evidence

    def test_transaction_rollback_does_not_checkpoint(self):
        worker = Worker(self.store, self.run_id, FakeGitHub())
        original = worker.save_search
        def crash(db, payload, data):
            original(db, payload, data)
            raise RuntimeError('injected crash')
        worker.save_search = crash
        worker.run(max_steps=1)
        self.assertEqual(self.store.rows("SELECT count(*) n FROM tasks WHERE kind='repository'")[0]['n'], 0)
        self.assertEqual(self.store.rows('SELECT state FROM tasks')[0]['state'], 'pending')

    def test_crash_lease_reclaims_running_task(self):
        with self.store.transaction() as db:
            db.execute("UPDATE runs SET state='running',worker_owner='dead',lease_until=0")
            db.execute("UPDATE tasks SET state='running'")
        self.complete()
        self.assertEqual(self.store.stats(self.run_id)['state'], 'completed')

    def test_live_lease_excludes_second_worker(self):
        a = Worker(self.store, self.run_id, FakeGitHub())
        b = Worker(self.store, self.run_id, FakeGitHub())
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())
        self.store.set_state(self.run_id, 'paused')
        self.assertFalse(a.tick())

    def test_pause_resume_and_cancel(self):
        self.store.set_state(self.run_id, 'paused')
        self.complete()
        self.assertEqual(self.store.stats(self.run_id)['enriched'], 0)
        self.store.set_state(self.run_id, 'queued')
        self.complete()
        self.assertEqual(self.store.stats(self.run_id)['enriched'], 1)
        self.store.set_state(self.run_id, 'cancelled')
        self.complete()
        self.assertEqual(self.store.run(self.run_id)['state'], 'cancelled')

    def test_candidate_cap_and_org_filter(self):
        with self.store.transaction() as db:
            db.execute('UPDATE runs SET config=? WHERE id=?', (json.dumps(default_config(max_candidates=1)), self.run_id))
            self.assertTrue(self.store.add_candidate(db, self.run_id, USER, REPO, 'owner', 'agents', REPO['html_url']))
            self.assertFalse(self.store.add_candidate(db, self.run_id, {**USER, 'id': 18, 'login': 'other'}, REPO, 'owner', 'agents', REPO['html_url']))
            self.assertFalse(self.store.add_candidate(db, self.run_id, {**USER, 'id': 19, 'type': 'Organization'}, REPO, 'owner', 'agents', REPO['html_url']))

    def test_partitions_are_disjoint_and_checkpointed(self):
        p = {'start': '2026-01-01', 'end': '2026-01-10', 'page': 1, 'root': '0', 'category': 'agents', 'query': 'agent'}
        a, b = split_window(p)
        self.assertEqual(a['end'], '2026-01-05')
        self.assertEqual(b['start'], '2026-01-06')
        worker = Worker(self.store, self.run_id, FakeGitHub())
        with self.store.transaction() as db:
            worker.save_search(db, p, {'total_count': 1001, 'items': []})
        self.assertEqual(len(self.store.rows("SELECT * FROM tasks WHERE task_key LIKE '0:%'")), 2)

    def test_repository_search_pagination(self):
        worker = Worker(self.store, self.run_id, FakeGitHub())
        worker.config['repositories_per_query'] = 150
        p = {'start': '2026-01-01', 'end': '2026-12-12', 'root': '0', 'page': 1, 'category': 'agents', 'query': 'agent'}
        repos = [{**REPO, 'id': n, 'full_name': f'builder/r{n}'} for n in range(100, 200)]
        with self.store.transaction() as db:
            worker.save_search(db, p, {'total_count': 150, 'items': repos})
        self.assertTrue(self.store.rows("SELECT * FROM tasks WHERE kind='search' AND json_extract(payload,'$.page')=2"))

    def test_star_alone_does_not_score_as_builder(self):
        evidence = [{'repo': REPO, 'readme': README, 'relationship': 'stargazer', 'source_url': REPO['html_url']}]
        self.assertEqual(assess(USER, evidence)['score'], 0)

    def test_profile_updated_is_not_activity(self):
        e = [{'repo': {**REPO, 'created_at': '2020-01-01'}, 'readme': 'hackathon', 'relationship': 'owner', 'source_url': REPO['html_url']}]
        score = assess({**USER, 'updated_at': RECENT}, e)
        self.assertEqual(score['components']['activity'], 0)
        self.assertFalse(score['hackathon_evidence'])

    def test_no_country_guess_for_unknown(self):
        self.assertEqual(geography('Remote')[0], 'Unknown')
        self.assertEqual(geography('Toronto, Canada')[0], 'Canada')

    def test_consent_requires_provenance_atomic_import(self):
        self.complete()
        with self.assertRaises(ValueError):
            import_tracking_rows(self.store, [{'github_username': 'builder', 'newsletter_subscription_status': 'subscribed'}])
        self.assertFalse(self.store.rows('SELECT * FROM tracking'))
        import_tracking_rows(self.store, [{'github_username': 'builder', 'registration_status': 'approved'}])
        self.assertEqual(self.store.rows('SELECT * FROM tracking')[0]['newsletter'], 'unknown')

    def test_legacy_matching_and_suppression(self):
        self.complete()
        import_legacy_rows(self.store, [{'Username': 'BUILDER', 'Status': 'DO NOT CONTACT', 'Email': USER['email']}], 'legacy.csv')
        row = export_rows(self.store, self.run_id)[0]
        self.assertTrue(row['existing_dataset_match'])
        self.assertEqual(row['outreach_eligibility'], 'suppressed')

    def test_safe_csv_and_excel(self):
        rows = [{'name': '=HYPERLINK("bad")', 'bio': '@evil', 'score': 35}]
        self.assertIn(b"'=HYPERLINK", csv_bytes(rows))
        from openpyxl import load_workbook
        workbook = load_workbook(io.BytesIO(excel_bytes(rows)))
        self.assertEqual(workbook.active['A2'].data_type, 's')
        self.assertTrue(workbook.active['A2'].value.startswith("'="))

    def test_backup_is_consistent(self):
        self.complete()
        path = Path(self.tmp.name)/'backup.db'
        self.store.backup(path)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(db.execute('SELECT count(*) FROM developers').fetchone()[0], 1)

    def client(self, responses, **kwargs):
        session = FakeSession(responses)
        return GitHubClient('not-a-real-token', self.store, self.run_id, interval=0, session=session, **kwargs), session

    def test_rate_limit_persists_across_restart(self):
        client, _ = self.client([FakeResponse(403, headers={'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(time.time()+120)})])
        with self.assertRaises(Deferred): client.get('/users/builder')
        another, session = self.client([])
        with self.assertRaises(Deferred): another.get('/users/other')
        self.assertFalse(session.calls)

    def test_secondary_rate_limit_waits_at_least_minute(self):
        client, _ = self.client([FakeResponse(429, headers={'Retry-After': '2'})])
        before = time.time()
        with self.assertRaises(Deferred) as ctx: client.get('/users/builder')
        self.assertGreaterEqual(ctx.exception.until-before, 60)

    def test_cache_replay_and_conditional_request(self):
        client, session = self.client([FakeResponse(200, USER, {'ETag': 'abc'}), FakeResponse(304)])
        self.assertEqual(client.get('/users/builder', ttl=-1)['id'], 17)
        self.assertEqual(client.get('/users/builder')['id'], 17)
        self.assertEqual(session.calls[1][1]['headers']['If-None-Match'], 'abc')
        client.get('/users/builder')
        self.assertEqual(len(session.calls), 2)

    def test_auth_request_cap_and_network_failures(self):
        client, _ = self.client([FakeResponse(401)])
        with self.assertRaises(BudgetReached): client.get('/users/builder')
        client, _ = self.client([requests.ConnectionError('secret should never be logged')])
        with self.assertRaises(Deferred) as ctx: client.get('/users/builder')
        self.assertNotIn('secret', str(ctx.exception))
        client, session = self.client([], max_requests=0)
        with self.assertRaises(BudgetReached): client.get('/users/builder')
        self.assertFalse(session.calls)

    def test_search_client_parameter_binding(self):
        client, _ = self.client([FakeResponse(200, {'items': []})])
        self.assertEqual(client.get('/search/repositories', {'q': 'agent'})['items'], [])

    def test_commit_contacts_are_not_cached(self):
        payload = [{'author': USER, 'sha': 'abc', 'html_url': REPO['html_url'],
                    'commit': {'author': {'email': 'metadata-only@example.net', 'date': RECENT},
                               'verification': {'payload': 'metadata-only@example.net'}}}]
        client, _ = self.client([FakeResponse(200, payload)])
        client.get('/repos/builder/project/commits')
        cached = self.store.rows('SELECT body FROM cache')[0]['body']
        self.assertNotIn('metadata-only', cached)

    def test_published_contact_preference_suppresses_profile_email(self):
        worker = Worker(self.store, self.run_id, FakeGitHub())
        with self.store.transaction() as db:
            worker._repo(db, REPO, README)
            self.store.add_candidate(db, self.run_id, USER, REPO, 'owner', 'agents', REPO['html_url'])
            worker.save_profile(db, {'id': 17}, ({**USER, 'bio': 'No cold emails'}, [], ''))
        self.assertEqual(export_rows(self.store, self.run_id)[0]['outreach_eligibility'], 'suppressed')

    def test_renamed_username_retains_numeric_identity(self):
        with self.store.transaction() as db:
            self.store.add_candidate(db, self.run_id, USER, REPO, 'owner', 'agents', REPO['html_url'])
            self.store.add_candidate(db, self.run_id, {**USER, 'login': 'renamed'}, REPO, 'owner', 'agents', REPO['html_url'])
        self.assertEqual(len(self.store.rows('SELECT * FROM developers')), 1)
        self.assertEqual(len(self.store.rows('SELECT * FROM aliases')), 2)

    def test_hard_process_exit_rolls_back_transaction(self):
        import subprocess
        import sys
        code = '''import sqlite3,os,sys
db=sqlite3.connect(sys.argv[1]);db.execute('BEGIN IMMEDIATE')
db.execute("INSERT INTO developers(github_id,username,discovered_at) VALUES(999,'crashed','now')")
os._exit(19)
'''
        result = subprocess.run([sys.executable, '-B', '-c', code, str(self.store.path)])
        self.assertEqual(result.returncode, 19)
        self.assertFalse(self.store.rows('SELECT * FROM developers WHERE github_id=999'))

    def test_api_errors_have_bounded_task_retries(self):
        class FailingGitHub:
            def get(self, *args, **kwargs):
                raise APIError('GitHub request failed (422)')
        worker = Worker(self.store, self.run_id, FailingGitHub())
        for _ in range(5):
            with self.store.transaction() as db:
                db.execute('UPDATE tasks SET available_at=0')
            worker.run(max_steps=1)
        self.assertEqual(self.store.rows('SELECT state FROM tasks')[0]['state'], 'failed')

    def test_new_run_does_not_export_prior_enrichment_as_processed(self):
        self.complete()
        other = self.store.create_run(default_config(), [])
        with self.store.transaction() as db:
            self.store.add_candidate(db, other, USER, REPO, 'owner', 'agents', REPO['html_url'])
        self.assertEqual(pilot_report(self.store, other)['enriched_profiles'], 0)

    def test_dense_single_day_partitions_have_distinct_keys(self):
        p = {'start': '2026-01-01', 'end': '2026-01-01', 'root': 'dense', 'page': 1, 'category': 'agents', 'query': 'agent'}
        worker = Worker(self.store, self.run_id, FakeGitHub())
        with self.store.transaction() as db:
            worker.save_search(db, p, {'total_count': 1001})
        tasks = self.store.rows("SELECT task_key,payload FROM tasks WHERE task_key LIKE 'dense:%'")
        self.assertEqual(len(tasks), 5)
        self.assertEqual(len({r['task_key'] for r in tasks}), 5)
        for r in tasks:
            self.assertTrue(json.loads(r['payload'])['language_partition'])

    def test_overlapping_query_families_respect_per_root_cap(self):
        worker = Worker(self.store, self.run_id, FakeGitHub())
        worker.config['repositories_per_query'] = 1
        p = {'start': '2026-01-01', 'end': '2026-12-12', 'root': '0', 'page': 1, 'category': 'agents', 'query': 'agent'}
        with self.store.transaction() as db:
            worker.save_search(db, p, {'total_count': 1, 'items': [REPO]})
            worker.save_search(db, {**p, 'root': '1'}, {'total_count': 1, 'items': [REPO]})
        self.assertEqual(self.store.rows('SELECT repository_count FROM query_progress WHERE root=?', ('1',))[0]['repository_count'], 1)

    def test_report_artifacts_are_consistent(self):
        from zynd_growth.report import write_report
        self.complete()
        output = Path(self.tmp.name)/'report'
        report = write_report(self.store, self.run_id, output)
        self.assertEqual(report['integrity_check'], 'ok')
        self.assertEqual(report['duplicate_numeric_ids'], 0)
        self.assertTrue((output/'developers.xlsx').exists())

    def test_profile_readmes_and_star_lists_are_not_project_evidence(self):
        for repo in [{**REPO, 'name': 'builder'}, {**REPO, 'name': 'awesome-stars'},
                     {**REPO, 'description': 'Automatically collected AI repos, tools, papers'},
                     {**REPO, 'description': 'A curated list of AI agents for marketing'}]:
            evidence = [{'repo': repo, 'readme': README, 'relationship': 'owner', 'source_url': repo['html_url']}]
            self.assertEqual(assess(USER, evidence)['score'], 0)

    def test_newsletter_import_cannot_erase_registration(self):
        self.complete()
        import_tracking_rows(self.store, [{'github_username': 'builder', 'registration_status': 'approved'}])
        import_tracking_rows(self.store, [{'github_username': 'builder', 'newsletter_subscription_status': 'subscribed',
                                           'consent_source_url': 'https://example.org/signup',
                                           'consent_wording': 'I want the newsletter', 'consent_timestamp': RECENT}])
        state = self.store.rows('SELECT * FROM tracking')[0]
        self.assertEqual(state['registration'], 'approved')
        self.assertEqual(state['newsletter'], 'subscribed')

    def test_excel_preserves_long_evidence_in_overflow_sheet(self):
        from openpyxl import load_workbook
        value = 'evidence '+('https://github.com/builder/project/commit/abc\n'*1000)
        workbook = load_workbook(io.BytesIO(excel_bytes([{'evidence': value, 'bio': 'a\x00b'}])))
        chunks = list(workbook['Long values'].iter_rows(min_row=2, values_only=True))
        self.assertEqual(''.join(row[3] for row in chunks), value)
        self.assertEqual(workbook['Developers']['B2'].value, 'ab')

    def test_scoring_honors_shorter_activity_window(self):
        repo = {**REPO, 'pushed_at': (NOW-timedelta(days=60)).isoformat()}
        evidence = [{'repo': repo, 'readme': README, 'relationship': 'owner', 'source_url': REPO['html_url']}]
        self.assertEqual(assess(USER, evidence, activity_days=30)['score'], 0)

    def test_cache_eviction_preserves_profiles_and_rate_cooldowns(self):
        self.complete()
        with self.store.transaction() as db:
            db.execute('INSERT INTO cache VALUES(?,?,?,?)', ('rate:core','{}',None,time.time()+500))
            db.execute('INSERT INTO cache VALUES(?,?,?,?)', ('https://api.github.com/old','x'*500,None,time.time()+100))
            db.execute('INSERT INTO cache VALUES(?,?,?,?)', ('https://api.github.com/new','y'*500,None,time.time()+200))
        self.store.prune_cache(max_bytes=500)
        self.assertEqual(len(self.store.rows('SELECT * FROM developers')), 1)
        self.assertTrue(self.store.rows("SELECT * FROM cache WHERE url='rate:core'"))
        self.assertFalse(self.store.rows("SELECT * FROM cache WHERE url LIKE '%/old'"))
        self.assertTrue(self.store.rows("SELECT * FROM cache WHERE url LIKE '%/new'"))

    def test_explicit_country_names_are_not_left_unmapped(self):
        self.assertEqual(geography('Austria')[0], 'Austria')
        self.assertEqual(geography('Šibenik, Croatia')[0], 'Croatia')
        self.assertEqual(geography('Warsaw, Poland')[0], 'Poland')
        self.assertEqual(geography('India / USA')[0], 'Unknown')


if __name__ == '__main__':
    unittest.main()
