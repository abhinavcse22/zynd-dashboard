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
from zynd_growth.worker import Worker, default_config, normalize_public_email, requeue_missing_contacts
from zynd_growth.github_client import GitHubClient, Deferred, BudgetReached, APIError
from zynd_growth.queries import (
    SEED_TARGET_REPOS,
    USER_SEARCH_QUERIES,
    build_queries,
    recent_hackathon_repos,
    split_window,
)
from zynd_growth.scoring import assess, geography
from zynd_growth.exports import csv_bytes, excel_bytes, explorer_rows, export_rows, filter_rows, pilot_report, substack_csv_bytes
from zynd_growth.tracking import import_tracking_rows, import_legacy_rows


NOW = datetime.now(timezone.utc)
RECENT = (NOW-timedelta(days=5)).isoformat()
USER = {'id': 17, 'login': 'builder', 'type': 'User', 'html_url': 'https://github.com/builder',
        'name': 'Builder', 'bio': 'Student building agents', 'location': 'Delhi, India',
        'email': 'builder@domain.io', 'blog': 'https://example.org'}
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
        if path.endswith('/contributors') or path.endswith('/forks'):
            return []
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
        self.assertEqual(self.store.stats(other)['duplicate_count'], 2)  # cross-run cache skips redundant own-project fetch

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

    def test_commit_author_metadata_is_cached(self):
        payload = [{'author': USER, 'sha': 'abc', 'html_url': REPO['html_url']+'/commit/abc',
                    'commit': {'author': {'name': 'Builder', 'email': 'metadata-only@example.net', 'date': RECENT},
                               'verification': {'payload': 'should-not-cache'}}}]
        client, _ = self.client([FakeResponse(200, payload)])
        client.get('/repos/builder/project/commits')
        cached = json.loads(self.store.rows('SELECT body FROM cache')[0]['body'])[0]
        self.assertEqual(cached['sha'], 'abc')
        self.assertEqual(cached['html_url'], REPO['html_url']+'/commit/abc')
        self.assertEqual(cached['commit']['author']['name'], 'Builder')
        self.assertEqual(cached['commit']['author']['email'], 'metadata-only@example.net')
        self.assertEqual(cached['commit']['author']['date'], RECENT)
        self.assertNotIn('verification', cached['commit'])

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

    def test_shared_email_validator_filters_noreply_bot_and_invalid(self):
        self.assertEqual(normalize_public_email('  Alice.Dev@Domain.IO  '), 'alice.dev@domain.io')
        for bad in [
            '', None, 'not-an-email', '@domain.io', 'bad@domain',
            '12345+alice@users.noreply.github.com', 'noreply@company.io',
            'bot@company.io', 'ci-bot@company.io', 'renovate[bot]@users.noreply.github.com',
            'dev[bot]@domain.io', 'test@example.com', 'user@sub.example.com',
            'admin@localhost', 'admin@localhost.localdomain',
            'user@company.com', 'hello@yourdomain.com', 'ana@example.org',
            'metadata-only@example.net', 'hello@test.com',
            'glens-ai-runner@glens-ai.iam.gserviceaccount.com',
            'sa@iam.gserviceaccount.com',
        ]:
            with self.subTest(email=bad):
                self.assertIsNone(normalize_public_email(bad))
        self.assertEqual(normalize_public_email('founder@realcompany.com'), 'founder@realcompany.com')

    def test_direct_layer1_layer3_layer4_extraction_skips_events(self):
        no_email_user = {
            **USER, 'email': '17+builder@users.noreply.github.com',
            'bio': 'AI engineer | alice@BuilderBio.io | @builder_x | https://builder.dev',
            'blog': '', 'twitter_username': None,
        }
        repo2 = {**REPO, 'id': 82, 'full_name': 'builder/other-agent', 'name': 'other-agent',
                 'html_url': 'https://github.com/builder/other-agent'}
        repo3 = {**REPO, 'id': 84, 'full_name': 'builder/third-agent', 'name': 'third-agent',
                 'html_url': 'https://github.com/builder/third-agent'}
        fork_repo = {**REPO, 'id': 83, 'full_name': 'builder/forked-agent', 'name': 'forked-agent',
                     'fork': True, 'html_url': 'https://github.com/builder/forked-agent'}
        profile_readme = (
            'Reach out anytime: profile.readme@domain.io\n'
            'LinkedIn: https://www.linkedin.com/in/builder-dev/\n'
            'Twitter: https://twitter.com/builder_x\n'
            'Portfolio: https://portfolio.builder.dev\n'
            '![badge](https://img.shields.io/badge/test-blue.svg)\n'
            'Ignore: bot@domain.io and test@example.com and me@users.noreply.github.com'
        )
        project_readme = (
            'Author line without mailto: project.readme@domain.io\n'
            'Docs at https://docs.builder.dev and https://github.com/builder/sales-agent\n'
        )
        commit_calls = []

        class DirectEnrichGitHub:
            def get(self, path, params=None, **kwargs):
                if '/events/public' in path:
                    raise AssertionError('Layer 2 /events/public must never be called')
                if path == '/users/builder':
                    return no_email_user
                if path == '/users/builder/repos':
                    return [fork_repo, REPO, repo2, repo3]
                if path == '/repos/builder/sales-agent/commits':
                    commit_calls.append((path, params))
                    return [{'author': {'login': 'builder'}, 'sha': 'c1',
                             'html_url': 'https://github.com/builder/sales-agent/commit/c1',
                             'commit': {'author': {'name': 'Builder', 'email': 'noreply@github.com', 'date': RECENT}}}]
                if path == '/repos/builder/other-agent/commits':
                    commit_calls.append((path, params))
                    return [{'author': {'login': 'builder'}, 'sha': 'c2',
                             'html_url': 'https://github.com/builder/other-agent/commit/c2',
                             'commit': {'author': {'name': 'Builder', 'email': 'Commit.User@Domain.IO', 'date': RECENT}}}]
                raise AssertionError(path)

            def readme(self, repo):
                if repo == 'builder/builder':
                    return profile_readme
                return project_readme

        worker = Worker(self.store, self.run_id, DirectEnrichGitHub())
        with self.store.transaction() as db:
            worker._repo(db, REPO, README)
            self.store.add_candidate(db, self.run_id, no_email_user, REPO, 'owner', 'agents', REPO['html_url'])
        fetched = worker.fetch_profile({'id': 17, 'login': 'builder'})
        with self.store.transaction() as db:
            worker.save_profile(db, {'id': 17, 'login': 'builder'}, fetched)

        self.assertEqual(len(commit_calls), 2)
        self.assertEqual(commit_calls[0], ('/repos/builder/sales-agent/commits', {'author': 'builder', 'per_page': 5}))
        self.assertEqual(commit_calls[1], ('/repos/builder/other-agent/commits', {'author': 'builder', 'per_page': 5}))

        contacts = self.store.rows('SELECT kind, value, source_url FROM contacts WHERE github_id=17')
        emails = {r['value']: r['source_url'] for r in contacts if r['kind'] == 'email'}
        self.assertEqual(emails['commit.user@domain.io'], 'github_repo_commits: https://github.com/builder/other-agent/commit/c2')
        self.assertEqual(emails['alice@builderbio.io'], 'github_profile: https://github.com/builder')
        self.assertEqual(emails['profile.readme@domain.io'], 'github_profile_readme: https://github.com/builder/builder/blob/HEAD/README.md')
        self.assertEqual(emails['project.readme@domain.io'], 'github_project_readme: https://github.com/builder/sales-agent/blob/HEAD/README.md')
        self.assertNotIn('bot@domain.io', emails)
        self.assertNotIn('test@example.com', emails)
        self.assertNotIn('noreply@github.com', emails)
        self.assertNotIn('17+builder@users.noreply.github.com', emails)

        linkedin = [r['value'] for r in contacts if r['kind'] == 'linkedin']
        self.assertEqual(linkedin, ['https://www.linkedin.com/in/builder-dev'])
        socials = [r['value'] for r in contacts if r['kind'] == 'social']
        self.assertEqual(socials, ['https://x.com/builder_x'])
        websites = {r['value'] for r in contacts if r['kind'] == 'website'}
        self.assertIn('https://builder.dev', websites)
        self.assertIn('https://portfolio.builder.dev', websites)
        self.assertIn('https://docs.builder.dev', websites)
        self.assertFalse(any('shields.io' in w or 'github.com' in w for w in websites))

    def test_adaptive_rate_pacing_and_thread_safe_token_rotation(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading

        single = GitHubClient('tok-only', self.store, self.run_id, session=FakeSession([]))
        self.assertEqual(single.interval, 0.6)

        multi = GitHubClient(['tok-1', 'tok-2', 'tok-3'], self.store, self.run_id, session=FakeSession([]))
        self.assertEqual(multi.interval, 0.35)

        # Low remaining slows down only that token; healthy remaining restores default interval.
        multi._adapt_token_pacing(0, {'X-RateLimit-Remaining': '50'})
        self.assertGreaterEqual(multi.token_intervals[0], 1.0)
        self.assertEqual(multi.token_intervals[1], 0.35)
        multi._adapt_token_pacing(0, {'X-RateLimit-Remaining': '500'})
        self.assertEqual(multi.token_intervals[0], 0.35)
        multi._adapt_token_pacing(1, {}, rate_limited=True)
        self.assertGreaterEqual(multi.token_intervals[1], 1.5)

        # Concurrent HTTP requests rotate tokens safely without losing requests or sharing races.
        seen_auth = []
        auth_lock = threading.Lock()

        class ThreadSafeSession:
            def get(self, url, headers=None, **kwargs):
                with auth_lock:
                    seen_auth.append(headers['Authorization'])
                time.sleep(0.01)
                return FakeResponse(200, {'id': 1, 'login': 'u'}, {'X-RateLimit-Remaining': '4000'})

        client = GitHubClient(['t1', 't2'], self.store, self.run_id, interval=0, session=ThreadSafeSession())
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda i: client.get(f'/users/u{i}'), range(8)))
        self.assertEqual(len(results), 8)
        self.assertEqual(len(seen_auth), 8)
        self.assertEqual(seen_auth.count('Bearer t1'), 4)
        self.assertEqual(seen_auth.count('Bearer t2'), 4)

    def test_concurrent_profile_batch_execution(self):
        import threading
        active = 0
        peak_active = 0
        lock = threading.Lock()
        users = {
            i: {**USER, 'id': i, 'login': f'dev{i}', 'html_url': f'https://github.com/dev{i}',
                'email': f'dev{i}@domain.io'}
            for i in range(101, 107)
        }
        repos = {
            i: {**REPO, 'id': 200 + i, 'full_name': f'dev{i}/agent-{i}',
                'owner': users[i], 'html_url': f'https://github.com/dev{i}/agent-{i}'}
            for i in range(101, 107)
        }

        class ConcurrentGitHub:
            tokens = ['tok-1', 'tok-2']

            def get(self, path, params=None, **kwargs):
                nonlocal active, peak_active
                if path.startswith('/users/') and not path.endswith('/repos'):
                    login = path.split('/')[2]
                    uid = int(login.replace('dev', ''))
                    with lock:
                        active += 1
                        peak_active = max(peak_active, active)
                    try:
                        time.sleep(0.05)
                        return users[uid]
                    finally:
                        with lock:
                            active -= 1
                if path.endswith('/repos'):
                    login = path.split('/')[2]
                    uid = int(login.replace('dev', ''))
                    return [repos[uid]]
                raise AssertionError(path)

            def readme(self, repo):
                return README

        run_id = self.store.create_run(default_config(target_profiles=10, profile_concurrency=4, stargazer_repositories=0), [])
        with self.store.transaction() as db:
            for i in range(101, 107):
                self.store.enqueue(db, run_id, 'profile', str(i), {'id': i, 'login': f'dev{i}'})
                db.execute('INSERT INTO run_developers(run_id,github_id) VALUES(?,?)', (run_id, i))
                db.execute('INSERT INTO developers(github_id,username,discovered_at) VALUES(?,?,?)', (i, f'dev{i}', RECENT))

        Worker(self.store, run_id, ConcurrentGitHub()).run()
        stats = self.store.stats(run_id)
        self.assertEqual(stats['state'], 'completed')
        self.assertEqual(stats['enriched'], 6)
        self.assertGreaterEqual(peak_active, 2)
        rows = export_rows(self.store, run_id)
        self.assertEqual({r['public_contact_email'] for r in rows}, {f'dev{i}@domain.io' for i in range(101, 107)})

    def test_user_search_queries_and_candidate_admission(self):
        # Default query generation includes all 9 Delhi NCR / India user search queries.
        queries = build_queries(prioritize_india=True)
        user_queries = [q for q in queries if q.get('kind') == 'user_search']
        self.assertEqual([q['query'] for q in user_queries], USER_SEARCH_QUERIES)
        self.assertTrue(all(q['category'] == 'delhi_india_users' for q in user_queries))

        # Explicitly selecting only 'agents' with prioritize_india=False omits user search.
        agent_only = build_queries(['agents'], prioritize_india=False)
        self.assertFalse(any(q.get('kind') == 'user_search' for q in agent_only))

        # Explicitly selecting 'delhi_india_users' creates user_search tasks in the store.
        delhi_queries = build_queries(['delhi_india_users'])
        self.assertEqual(len(delhi_queries), len(USER_SEARCH_QUERIES))
        run_id = self.store.create_run(
            default_config(target_profiles=50, max_candidates=50, max_candidates_per_repo=2,
                           stargazer_repositories=0, user_search_pages=2),
            delhi_queries[:1],
        )
        task = self.store.rows('SELECT kind, payload FROM tasks WHERE run_id=?', (run_id,))[0]
        self.assertEqual(task['kind'], 'user_search')

        # 30 users returned (> max_candidates_per_repo=2) plus a bot and an org.
        search_items = [
            {'id': 500 + i, 'login': f'delhidev{i}', 'type': 'User', 'html_url': f'https://github.com/delhidev{i}'}
            for i in range(30)
        ] + [
            {'id': 999, 'login': 'dependabot[bot]', 'type': 'User', 'html_url': 'https://github.com/dependabot'},
            {'id': 998, 'login': 'some-org', 'type': 'Organization', 'html_url': 'https://github.com/some-org'},
        ]

        class UserSearchGitHub:
            def get(self, path, params=None, **kwargs):
                if path == '/search/users':
                    return {'total_count': 30, 'items': search_items}
                if path.startswith('/users/') and not path.endswith('/repos'):
                    login = path.split('/')[2]
                    uid = 500 + int(login.replace('delhidev', ''))
                    return {**USER, 'id': uid, 'login': login, 'location': 'Noida, India',
                            'email': f'{login}@domain.io', 'html_url': f'https://github.com/{login}'}
                if path.endswith('/repos'):
                    login = path.split('/')[2]
                    uid = 500 + int(login.replace('delhidev', ''))
                    return [{**REPO, 'id': 1000 + uid, 'full_name': f'{login}/ai-agent',
                             'owner': {'id': uid, 'login': login}, 'html_url': f'https://github.com/{login}/ai-agent'}]
                raise AssertionError(path)

            def readme(self, repo):
                return README

        Worker(self.store, run_id, UserSearchGitHub()).run()
        stats = self.store.stats(run_id)
        self.assertEqual(stats['state'], 'completed')
        self.assertEqual(stats['candidates'], 30)
        self.assertEqual(stats['enriched'], 30)
        self.assertEqual(stats['qualified'], 30)
        rows = export_rows(self.store, run_id)
        self.assertTrue(all('user_search:delhi_india_users' in r['discovery_source'] for r in rows))
        self.assertTrue(all(r['region_segment'] == 'delhi_ncr' for r in rows))

    def test_case_insensitive_contact_deduplication(self):
        worker = Worker(self.store, self.run_id, FakeGitHub())
        user = {
            **USER,
            'email': 'Builder@Domain.IO',
            'bio': 'Email me at builder@domain.io or BUILDER@DOMAIN.IO',
        }
        with self.store.transaction() as db:
            worker._repo(db, REPO, README)
            self.store.add_candidate(db, self.run_id, user, REPO, 'owner', 'agents', REPO['html_url'])
            worker.save_profile(db, {'id': 17, 'login': 'builder'}, (
                user,
                [(REPO, 'Contact: builder@domain.io')],
                'Mail: BUILDER@domain.io',
                [{'type': 'PushEvent', 'repo': {'name': 'builder/sales-agent'},
                  'payload': {'commits': [{'sha': 'e1', 'author': {'name': 'builder', 'email': 'builder@DOMAIN.io'}}]}}],
                [(REPO, [{'author': {'login': 'builder'}, 'sha': 'c1',
                          'html_url': 'https://github.com/builder/sales-agent/commit/c1',
                          'commit': {'author': {'name': 'Builder', 'email': 'Builder@Domain.io'}}}])],
            ))
        email_rows = self.store.rows("SELECT value, source_url FROM contacts WHERE github_id=17 AND kind='email'")
        self.assertEqual(len(email_rows), 1)
        self.assertEqual(email_rows[0]['value'], 'builder@domain.io')
        self.assertEqual(email_rows[0]['source_url'], 'github_profile: https://github.com/builder')

        # Preference escalates to 'do not contact' without creating a duplicate row.
        with self.store.transaction() as db:
            worker._contact(db, 17, 'email', 'BUILDER@domain.io', 'https://other.example', 'do not contact', 'github_profile_readme')
        email_rows = self.store.rows("SELECT value, preferences FROM contacts WHERE github_id=17 AND kind='email'")
        self.assertEqual(len(email_rows), 1)
        self.assertEqual(email_rows[0]['preferences'], 'do not contact')

    def test_requeue_missing_contacts_runs_even_at_target_profiles(self):
        # Create a run at target_profiles=1 where the single qualified enriched profile has no email.
        no_email_user = {**USER, 'email': None, 'bio': ''}
        with self.store.transaction() as db:
            db.execute('UPDATE runs SET config=? WHERE id=?',
                       (json.dumps(default_config(target_profiles=1, stargazer_repositories=0)), self.run_id))
            worker = Worker(self.store, self.run_id, FakeGitHub())
            worker._repo(db, REPO, README)
            self.store.add_candidate(db, self.run_id, no_email_user, REPO, 'owner', 'agents', REPO['html_url'])
            worker.save_profile(db, {'id': 17, 'login': 'builder'}, (no_email_user, [(REPO, README)], ''))
            db.execute("UPDATE tasks SET state='done', attempts=3, error='old' WHERE run_id=? AND kind='profile'", (self.run_id,))
        self.assertEqual(export_rows(self.store, self.run_id)[0]['contact_channel'], 'social_only')

        requeued = requeue_missing_contacts(self.store, self.run_id, min_score=25)
        self.assertEqual(requeued, 1)
        task = self.store.rows("SELECT state, attempts, error FROM tasks WHERE run_id=? AND kind='profile'", (self.run_id,))[0]
        self.assertEqual((task['state'], task['attempts'], task['error']), ('pending', 0, ''))

        # Running the worker now executes the re-enrichment task even though enriched == target_profiles.
        Worker(self.store, self.run_id, FakeGitHub()).run()
        self.assertEqual(export_rows(self.store, self.run_id)[0]['public_contact_email'], 'builder@domain.io')
        # Calling again now returns 0 because the qualified developer already has an email.
        self.assertEqual(requeue_missing_contacts(self.store, self.run_id, min_score=25), 0)

    def test_sanitized_and_full_outreach_exports_respect_filters_and_formula_escaping(self):
        import csv
        from openpyxl import load_workbook
        self.complete()
        # Add a second developer (International, no email) to verify filter behavior
        intl_user = {**USER, 'id': 99, 'login': 'globaldev', 'html_url': 'https://github.com/globaldev',
                     'name': '=HYPERLINK("bad")', 'location': 'Berlin, Germany', 'email': None, 'bio': ''}
        intl_repo = {**REPO, 'id': 99, 'full_name': 'globaldev/voice-bot', 'owner': intl_user,
                     'html_url': 'https://github.com/globaldev/voice-bot', 'topics': ['voice']}
        with self.store.transaction() as db:
            w = Worker(self.store, self.run_id, FakeGitHub())
            w._repo(db, intl_repo, README)
            self.store.add_candidate(db, self.run_id, intl_user, intl_repo, 'owner', 'agents', intl_repo['html_url'])
            w.save_profile(db, {'id': 99, 'login': 'globaldev'}, (intl_user, [(intl_repo, README)], ''))
            w._contact(db, 17, 'linkedin', 'https://www.linkedin.com/in/builder', USER['html_url'], 'unknown', 'github_profile_readme')
            db.execute('UPDATE developers SET profile=? WHERE github_id=17',
                       (json.dumps({**USER, 'name': '=SUM(1,2)'}),))

        all_rows = export_rows(self.store, self.run_id)
        self.assertGreaterEqual(len(all_rows[0]), 37)

        filtered = filter_rows(all_rows, minimum=25, region='Delhi NCR', channel='Has Email', ecosystem='langgraph')
        self.assertEqual([r['github_username'] for r in filtered], ['builder'])

        # Default: Sanitized Research Export blanks email
        sanitized_csv = list(csv.DictReader(io.StringIO(csv_bytes(filtered).decode('utf-8-sig'))))
        self.assertEqual(sanitized_csv[0]['public_contact_email'], '')
        self.assertEqual(sanitized_csv[0]['full_name'], "'=SUM(1,2)")

        sanitized_wb = load_workbook(io.BytesIO(excel_bytes(filtered)), read_only=True)
        s_vals = list(sanitized_wb['Developers'].values)
        s_row = dict(zip(s_vals[0], s_vals[1]))
        self.assertFalse(s_row['public_contact_email'])
        self.assertEqual(s_row['full_name'], "'=SUM(1,2)")
        sanitized_wb.close()

        # Full Outreach Export preserves public contact fields while keeping formula escaping active
        outreach_csv = list(csv.DictReader(io.StringIO(csv_bytes(filtered, include_contacts=True).decode('utf-8-sig'))))
        self.assertEqual(outreach_csv[0]['public_contact_email'], 'builder@domain.io')
        self.assertEqual(outreach_csv[0]['contact_source'], 'github_profile: https://github.com/builder')
        self.assertEqual(outreach_csv[0]['linkedin_url'], 'https://www.linkedin.com/in/builder')
        self.assertEqual(outreach_csv[0]['website'], 'https://example.org')
        self.assertEqual(outreach_csv[0]['region_segment'], 'delhi_ncr')
        self.assertEqual(outreach_csv[0]['contact_channel'], 'email')
        self.assertEqual(outreach_csv[0]['full_name'], "'=SUM(1,2)")

        outreach_wb = load_workbook(io.BytesIO(excel_bytes(filtered, include_contacts=True)), read_only=True)
        o_vals = list(outreach_wb['Developers'].values)
        o_row = dict(zip(o_vals[0], o_vals[1]))
        self.assertEqual(o_row['public_contact_email'], 'builder@domain.io')
        self.assertEqual(o_row['contact_source'], 'github_profile: https://github.com/builder')
        self.assertEqual(o_row['linkedin_url'], 'https://www.linkedin.com/in/builder')
        self.assertEqual(o_row['website'], 'https://example.org')
        self.assertEqual(o_row['region_segment'], 'delhi_ncr')
        self.assertEqual(o_row['contact_channel'], 'email')
        self.assertEqual(o_row['full_name'], "'=SUM(1,2)")
        outreach_wb.close()

    def test_master_all_runs_deduplicated_view_and_export(self):
        import csv
        # Run 1: builder has score 30 and email only
        self.complete()
        # Run 2: builder appears again with higher score; plus second unique user dev2
        run2 = self.store.create_run(default_config(target_profiles=10, stargazer_repositories=0), [])
        dev2 = {**USER, 'id': 202, 'login': 'devtwo', 'html_url': 'https://github.com/devtwo',
                'location': 'Bengaluru, India', 'email': 'devtwo@domain.io', 'blog': ''}
        with self.store.transaction() as db:
            db.execute("UPDATE run_developers SET score=30, priority='Low' WHERE run_id=? AND github_id=17", (self.run_id,))
            db.execute('INSERT INTO run_developers(run_id,github_id,score,priority,assessment) VALUES(?,?,?,?,?)',
                       (run2, 17, 88, 'High', json.dumps({'country': 'India', 'categories': ['agents'], 'last_active': RECENT})))
            db.execute('INSERT INTO developers(github_id,username,profile,discovered_at,enriched_at) VALUES(?,?,?,?,?)',
                       (202, 'devtwo', json.dumps(dev2), RECENT, RECENT))
            db.execute('INSERT INTO run_developers(run_id,github_id,score,priority,assessment) VALUES(?,?,?,?,?)',
                       (run2, 202, 65, 'Medium', json.dumps({'country': 'India', 'categories': ['hackathon'], 'last_active': RECENT})))
            w = Worker(self.store, run2, FakeGitHub())
            w._contact(db, 17, 'linkedin', 'https://www.linkedin.com/in/builder-r2', USER['html_url'], 'unknown', 'github_profile_readme')
            w._contact(db, 202, 'email', 'devtwo@domain.io', dev2['html_url'], 'unknown', 'github_profile')

        master = self.store.list_master_developers(min_score=25)
        self.assertEqual([r['github_id'] for r in master], [17, 202])
        self.assertEqual(master[0]['score'], 88)
        self.assertEqual(master[0]['runs_seen'], 2)

        mstats = self.store.master_stats()
        self.assertEqual(mstats['total_runs'], 2)
        self.assertEqual(mstats['candidates'], 2)
        self.assertEqual(mstats['qualified'], 2)
        self.assertEqual(mstats['email_profiles'], 2)

        exp = explorer_rows(self.store, 'all', minimum=25)
        self.assertEqual([r['github_username'] for r in exp], ['builder', 'devtwo'])
        self.assertTrue(all(r['contact_channel'] == 'email' for r in exp))

        rows = export_rows(self.store, 'all')
        by_user = {r['github_username']: r for r in rows}
        self.assertEqual(by_user['builder']['relevance_score'], 88)
        self.assertEqual(by_user['builder']['public_contact_email'], 'builder@domain.io')
        self.assertEqual(by_user['builder']['linkedin_url'], 'https://www.linkedin.com/in/builder-r2')

        report = pilot_report(self.store, 'all')
        self.assertEqual(report['run_id'], 'all')
        self.assertEqual(report['total_runs'], 2)
        self.assertEqual(report['unique_qualified'], 2)
        self.assertEqual(report['published_email_profiles'], 2)

        outreach_csv = list(csv.DictReader(io.StringIO(csv_bytes(rows, include_contacts=True).decode('utf-8-sig'))))
        self.assertEqual({r['public_contact_email'] for r in outreach_csv}, {'builder@domain.io', 'devtwo@domain.io'})

    def test_contact_channel_has_email_filter_accuracy(self):
        self.complete()
        # Add social-only user and a user with whitespace-only email value
        ws_user = {**USER, 'id': 301, 'login': 'wsuser', 'email': None, 'blog': '', 'html_url': 'https://github.com/wsuser'}
        soc_user = {**USER, 'id': 302, 'login': 'socuser', 'email': None, 'blog': 'https://soc.dev', 'html_url': 'https://github.com/socuser'}
        with self.store.transaction() as db:
            for u in (ws_user, soc_user):
                db.execute('INSERT INTO developers(github_id,username,profile,discovered_at,enriched_at) VALUES(?,?,?,?,?)',
                           (u['id'], u['login'], json.dumps(u), RECENT, RECENT))
                db.execute('INSERT INTO run_developers(run_id,github_id,score,priority,assessment) VALUES(?,?,?,?,?)',
                           (self.run_id, u['id'], 50, 'Medium', json.dumps({'country': 'India', 'categories': ['agents']})))
            db.execute('INSERT INTO contacts VALUES(?,?,?,?,?,?)', (301, 'email', '   ', 'test', 'unknown', RECENT))
            db.execute('INSERT INTO contacts VALUES(?,?,?,?,?,?)', (302, 'social', 'https://x.com/socuser', 'test', 'unknown', RECENT))

        rows = explorer_rows(self.store, self.run_id, minimum=25)
        self.assertEqual([r['github_username'] for r in filter_rows(rows, minimum=25, channel='Has Email')], ['builder'])
        self.assertEqual([r['github_username'] for r in filter_rows(rows, minimum=25, channel='email')], ['builder'])
        self.assertEqual([r['github_username'] for r in filter_rows(rows, minimum=25, channel='Social Only')], ['socuser'])
        self.assertEqual([r['github_username'] for r in filter_rows(rows, minimum=25, channel='No Contact')], ['wsuser'])

    def test_seed_target_repos_recent_hackathon_and_expanded_india_queries(self):
        # 1. Seeded target repos enqueue directly as kind='repository' tasks.
        queries = build_queries(['hackathon', 'recent_hackathons', 'delhi_india_users'], include_seed_repos=True)
        seed_queries = [q for q in queries if q.get('kind') == 'repository']
        self.assertEqual(len(seed_queries), len(SEED_TARGET_REPOS))
        self.assertIn('n8n-io/n8n', {q['repo_full_name'] for q in seed_queries})
        self.assertIn('punkpeye/awesome-mcp-servers', {q['repo_full_name'] for q in seed_queries})

        # 2. Recent hackathon queries use dynamic created:>=YYYY-MM-DD and are tagged category='hackathon'.
        recent_qs = recent_hackathon_repos(days=180)
        self.assertEqual(len(recent_qs), 7)
        recent_in_build = [q for q in queries if 'created:>=' in q.get('query', '')]
        self.assertEqual(len(recent_in_build), 7)
        self.assertTrue(all(q['category'] == 'hackathon' for q in recent_in_build))
        self.assertTrue(all('pushed:>=' not in q['query'] for q in recent_in_build))

        # 3. Expanded India / Delhi NCR / Global user search queries.
        user_qs = [q['query'] for q in queries if q.get('kind') == 'user_search']
        self.assertEqual(len(user_qs), len(USER_SEARCH_QUERIES))
        self.assertGreaterEqual(len(SEED_TARGET_REPOS), 70)
        for expected in [
            'location:Pune repos:>3',
            'location:Delhi "AI" OR "agent" OR "LLM"',
            '"IIT Delhi" OR "DTU" OR "NSUT" OR "IIIT Delhi" repos:>2',
            'location:"San Francisco" "AI agent" OR "LLM" OR "GTM" repos:>5',
        ]:
            self.assertIn(expected, user_qs)

        # 4. fetch_search does NOT append a duplicate created: qualifier.
        seen_search = []
        class SearchCheckGitHub:
            def get(self, path, params=None, **kwargs):
                if path == '/search/repositories':
                    seen_search.append(params['q'])
                    return {'total_count': 0, 'items': []}
                if path == '/repos/punkpeye/awesome-mcp-servers':
                    return {**REPO, 'id': 777, 'full_name': 'punkpeye/awesome-mcp-servers', 'name': 'awesome-mcp-servers'}
                if path == '/repos/missing/renamed-repo':
                    raise APIError('GitHub request failed (404)')
                if path.endswith('/contributors'):
                    return [{'id': 888, 'login': 'contrib1', 'type': 'User', 'html_url': 'https://github.com/contrib1'}]
                if path.endswith('/forks'):
                    return [{'owner': {'id': 889, 'login': 'forker1', 'type': 'User', 'html_url': 'https://github.com/forker1'},
                             'html_url': 'https://github.com/forker1/awesome-mcp-servers', 'created_at': RECENT}]
                if path.endswith('/commits'):
                    return []
                raise AssertionError(path)
            def readme(self, repo):
                return README

        run_id = self.store.create_run(default_config(target_profiles=10, stargazer_repositories=0), queries)
        repo_tasks = self.store.rows("SELECT task_key FROM tasks WHERE run_id=? AND kind='repository'", (run_id,))
        self.assertEqual(len(repo_tasks), len(SEED_TARGET_REPOS))

        w = Worker(self.store, run_id, SearchCheckGitHub())
        w.fetch_search({**recent_in_build[0], 'page': 1, 'root': 'rh0'})
        self.assertEqual(seen_search[0].count('created:'), 1)

        # Renamed/missing seeded repo skips gracefully.
        missing = w.fetch_repository({'repo_full_name': 'missing/renamed-repo', 'category': 'agents', 'query': 'seed:missing/renamed-repo'})
        self.assertIsNone(missing['repo'])

        # Seeded awesome-mcp-servers admits contributors & forkers and enqueues contributors despite 'awesome' in name.
        seeded_payload = {'repo_full_name': 'punkpeye/awesome-mcp-servers', 'category': 'agents',
                          'root': 'seed:punkpeye/awesome-mcp-servers', 'query': 'seed:punkpeye/awesome-mcp-servers'}
        fetched = w.fetch_repository(seeded_payload)
        self.assertEqual(len(fetched['contributors']), 1)
        self.assertEqual(len(fetched['forks']), 1)
        with self.store.transaction() as db:
            w.save_repository(db, seeded_payload, fetched)
        self.assertTrue(self.store.rows("SELECT 1 FROM tasks WHERE run_id=? AND kind='contributors'", (run_id,)))
        self.assertTrue(self.store.rows("SELECT 1 FROM evidence WHERE run_id=? AND relationship='forker'", (run_id,)))

        # 5. Migration utility dry-run reads all 6 core tables cleanly.
        from zynd_growth.migrate_to_postgres import migrate_sqlite_to_postgres
        dry = migrate_sqlite_to_postgres(self.store.path, dry_run=True)
        self.assertTrue(dry['dry_run'])
        self.assertEqual(set(dry['rows']), {'runs', 'developers', 'run_developers', 'repositories', 'evidence', 'contacts'})
        self.assertGreaterEqual(dry['rows']['runs'], 1)

    def test_nul_bytes_stripped_in_migration_and_postgres_store(self):
        from zynd_growth.migrate_to_postgres import _read_sqlite_rows
        from zynd_growth.postgres_store import Connection

        with self.store.transaction() as db:
            db.execute(
                'INSERT INTO repositories(github_id,full_name,data,readme,fetched_at) VALUES(?,?,?,?,?)',
                (901, 'owner/nul\x00repo', '{"name":"nul\x00"}', 'hello\x00world\x00!', RECENT),
            )
        rows = _read_sqlite_rows(self.store.path, 'repositories', ['github_id', 'full_name', 'data', 'readme', 'fetched_at'])
        repo_row = next(r for r in rows if r[0] == 901)
        self.assertEqual(repo_row[1], 'owner/nulrepo')
        self.assertEqual(repo_row[2], '{"name":"nul"}')
        self.assertEqual(repo_row[3], 'helloworld!')
        self.assertTrue(all('\x00' not in v for r in rows for v in r if isinstance(v, str)))

        recorded = []
        class FakeRawCursor:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def executemany(self, sql, seq): recorded.append(('executemany', seq))
        class FakeRawConn:
            def execute(self, sql, args):
                recorded.append(('execute', args))
                class R:
                    rowcount = 1
                    def fetchone(self): return None
                    def fetchall(self): return []
                return R()
            def cursor(self): return FakeRawCursor()

        conn = Connection(FakeRawConn())
        conn.execute('UPDATE repositories SET readme=? WHERE github_id=?', ('bad\x00text', 901))
        conn.executemany('UPDATE repositories SET readme=? WHERE github_id=?', [('a\x00b', 1), ('c\x00d', 2)])
        self.assertEqual(recorded[0], ('execute', ('badtext', 901)))
        self.assertEqual(recorded[1], ('executemany', [('ab', 1), ('cd', 2)]))

    def test_explorer_rows_and_master_stats_avoid_n_plus_1_and_reuse_connection(self):
        # Populate 2 runs and 30 developers with contacts & repos
        run2 = self.store.create_run(default_config(target_profiles=50, stargazer_repositories=0), [])
        with self.store.transaction() as db:
            for i in range(30):
                uid = 1000 + i
                score = 10 if i < 10 else 60
                u = {**USER, 'id': uid, 'login': f'perfdev{i}', 'html_url': f'https://github.com/perfdev{i}', 'email': None}
                r = {**REPO, 'id': 2000 + i, 'full_name': f'perfdev{i}/agent', 'owner': u,
                     'html_url': f'https://github.com/perfdev{i}/agent'}
                db.execute('INSERT INTO developers(github_id,username,profile,discovered_at,enriched_at) VALUES(?,?,?,?,?)',
                           (uid, u['login'], json.dumps(u), RECENT, RECENT))
                db.execute('INSERT INTO run_developers(run_id,github_id,score,priority,assessment) VALUES(?,?,?,?,?)',
                           (self.run_id, uid, score, 'High' if score >= 25 else 'Low',
                            json.dumps({'country': 'India', 'categories': ['agents']})))
                if i % 2 == 0:
                    db.execute('INSERT INTO run_developers(run_id,github_id,score,priority,assessment) VALUES(?,?,?,?,?)',
                               (run2, uid, score + 10, 'High' if score >= 25 else 'Low',
                                json.dumps({'country': 'India', 'categories': ['hackathon']})))
                db.execute('INSERT INTO repositories(github_id,full_name,data,readme,fetched_at) VALUES(?,?,?,?,?)',
                           (r['id'], r['full_name'], json.dumps(r), README, RECENT))
                db.execute('INSERT INTO evidence(run_id,github_id,repo_id,relationship,category,source_url,activity_at,details) VALUES(?,?,?,?,?,?,?,?)',
                           (self.run_id, uid, r['id'], 'owner', 'agents', r['html_url'], RECENT, '{}'))
                if i % 3 == 0:
                    db.execute('INSERT INTO contacts VALUES(?,?,?,?,?,?)',
                               (uid, 'email', f'perf{i}@domain.io', 'github_profile', 'unknown', RECENT))

        # Wrap store.connect() to count connections opened and SQL statements executed.
        original_connect = self.store.connect
        counts = {'connects': 0, 'queries': 0}

        class CountingConn:
            def __init__(self, inner): self._inner = inner
            def execute(self, sql, args=()):
                counts['queries'] += 1
                return self._inner.execute(sql, args)
            def __getattr__(self, name): return getattr(self._inner, name)
            def __enter__(self):
                self._inner.__enter__()
                return self
            def __exit__(self, *args): return self._inner.__exit__(*args)

        def counting_connect():
            counts['connects'] += 1
            return CountingConn(original_connect())

        with patch.object(self.store, 'connect', side_effect=counting_connect):
            mstats = self.store.master_stats()
            self.assertEqual((counts['connects'], counts['queries']), (1, 2))
            self.assertEqual(mstats['candidates'], 30)
            self.assertEqual(mstats['qualified'], 20)
            self.assertEqual(mstats['email_profiles'], 10)
            self.assertEqual(mstats['qualified_with_email'], 6)

            counts['connects'] = counts['queries'] = 0
            rows = explorer_rows(self.store, 'all', minimum=25, include_projects=True)
            self.assertEqual((counts['connects'], counts['queries']), (1, 3))
            self.assertEqual(len(rows), 20)
            self.assertEqual(len(filter_rows(rows, minimum=25, channel='Has Email')), 6)

            counts['connects'] = counts['queries'] = 0
            rows_no_proj = explorer_rows(self.store, 'all', minimum=25, include_projects=False)
            self.assertEqual((counts['connects'], counts['queries']), (1, 2))
            self.assertEqual(len(rows_no_proj), 20)

            counts['connects'] = counts['queries'] = 0
            single_stats = self.store.stats(self.run_id)
            self.assertEqual((counts['connects'], counts['queries']), (1, 3))
            self.assertEqual(single_stats['qualified'], 20)

    def test_role_email_blocking_and_substack_export(self):
        import csv
        for role in ['info@acme.io', 'support@acme.io', 'admin@acme.io', 'hello@acme.io',
                     'sales@acme.io', 'no-reply@acme.io', 'donotreply@acme.io', 'founders@acme.io']:
            with self.subTest(role=role):
                self.assertIsNone(normalize_public_email(role))
        self.assertEqual(normalize_public_email('  Priya.Sharma@Acme.IO '), 'priya.sharma@acme.io')

        rows = [
            {'public_contact_email': 'priya.sharma@acme.io; info@acme.io', 'full_name': 'Priya',
             'github_username': 'priya', 'region_segment': 'delhi_ncr', 'relevance_score': 80,
             'technologies_used': 'langgraph; n8n', 'outreach_eligibility': 'review_required'},
            {'public_contact_email': 'PRIYA.SHARMA@acme.io', 'full_name': 'Priya Dup',
             'github_username': 'priya2', 'region_segment': 'india_other', 'relevance_score': 40,
             'technologies_used': 'rag', 'outreach_eligibility': 'review_required'},
            {'public_contact_email': 'support@acme.io', 'full_name': 'Support',
             'github_username': 'supp', 'region_segment': 'international', 'relevance_score': 90,
             'technologies_used': 'mcp', 'outreach_eligibility': 'review_required'},
            {'public_contact_email': 'blocked@acme.io', 'full_name': 'OptOut',
             'github_username': 'optout', 'region_segment': 'delhi_ncr', 'relevance_score': 95,
             'technologies_used': 'voice', 'outreach_eligibility': 'suppressed'},
        ]
        exported = list(csv.DictReader(io.StringIO(substack_csv_bytes(rows).decode('utf-8-sig'))))
        self.assertEqual(list(exported[0].keys()), ['Email', 'Name', 'GitHub', 'Region', 'Score', 'Top Stack'])
        self.assertEqual(len(exported), 1)
        self.assertEqual(exported[0]['Email'], 'priya.sharma@acme.io')
        self.assertEqual(exported[0]['Score'], '80')
        self.assertEqual(exported[0]['GitHub'], 'priya')

    def test_cross_run_cache_reuse_prefilter_and_profile_slimming(self):
        from zynd_growth.scoring import assess

        # 1. Enrich builder in Run 1 with extra non-essential GitHub API fields.
        bloated_user = {**USER, 'avatar_url': 'https://avatars/17', 'events_url': 'https://api/events',
                        'gists_url': 'https://api/gists', 'gravatar_id': 'xyz', 'node_id': 'U_17'}
        class BloatedGitHub(FakeGitHub):
            def get(self, path, params=None, **kwargs):
                if path == '/users/builder':
                    return bloated_user
                return super().get(path, params=params, **kwargs)

        Worker(self.store, self.run_id, BloatedGitHub()).run()
        saved_profile = json.loads(self.store.rows('SELECT profile FROM developers WHERE github_id=17')[0]['profile'])
        self.assertNotIn('avatar_url', saved_profile)
        self.assertNotIn('events_url', saved_profile)
        self.assertEqual(saved_profile['login'], 'builder')
        self.assertEqual(saved_profile['location'], 'Delhi, India')

        # 2. Run 2 reuses cached developer profile with 0 GitHub API calls.
        class ZeroCallGitHub:
            tokens = ['t1', 't2', 't3']
            def get(self, path, params=None, **kwargs):
                raise AssertionError(f'Cross-run cache should avoid calling {path}')
            def readme(self, repo):
                raise AssertionError(f'Cross-run cache should avoid readme {repo}')

        run2 = self.store.create_run(default_config(target_profiles=10, stargazer_repositories=0), [])
        with self.store.transaction() as db:
            self.store.add_candidate(db, run2, USER, REPO, 'owner', 'agents', REPO['html_url'])
        w2 = Worker(self.store, run2, ZeroCallGitHub())
        self.assertEqual(w2._profile_concurrency(), 12)  # min(12, max(4, 3 * 4))
        w2.run()
        self.assertEqual(self.store.stats(run2)['enriched'], 1)

        # 3. Smart pre-filter skips deep commit/README calls for low-score non-hub candidate.
        calls = []
        low_user = {
            'id': 444, 'login': 'plaindev', 'type': 'User', 'name': 'Plain Dev',
            'location': 'London, UK', 'bio': 'Hobbyist', 'email': None, 'blog': '',
            'html_url': 'https://github.com/plaindev',
        }
        plain_repo = {
            'id': 445, 'full_name': 'plaindev/notes', 'name': 'notes',
            'description': 'Personal markdown notes', 'topics': [],
            'html_url': 'https://github.com/plaindev/notes', 'owner': low_user,
            'created_at': RECENT, 'pushed_at': RECENT, 'language': 'Markdown',
            'fork': False, 'archived': False, 'private': False,
        }
        class TrackingGitHub:
            def get(self, path, params=None, **kwargs):
                calls.append(path)
                if path == '/users/plaindev':
                    return low_user
                if path == '/users/plaindev/repos':
                    return [plain_repo]
                raise AssertionError(f'Smart pre-filter should skip deep call: {path}')
            def readme(self, repo):
                raise AssertionError(f'Smart pre-filter should skip readme: {repo}')

        w3 = Worker(self.store, run2, TrackingGitHub())
        with self.store.transaction() as db:
            self.store.add_candidate(db, run2, low_user, plain_repo, 'owner', 'agents', plain_repo['html_url'])
        res = w3.fetch_profile({'id': 444, 'login': 'plaindev'})
        self.assertEqual(calls, ['/users/plaindev', '/users/plaindev/repos'])
        self.assertEqual(res[1], [])
        self.assertEqual(res[2], '')
        self.assertEqual(res[3], [])

        # 4. Pune treated as high-priority India hub (+10 bonus when prioritize_india=True).
        pune_score = assess({**low_user, 'location': 'Pune, India'},
                            [{'repo': REPO, 'readme': README, 'relationship': 'owner', 'source_url': REPO['html_url']}],
                            prioritize_india=True)
        self.assertEqual(pune_score['regional_priority_bonus'], 10)


if __name__ == '__main__':
    unittest.main()
