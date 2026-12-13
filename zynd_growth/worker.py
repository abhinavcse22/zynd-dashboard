"""Run with python -m zynd_growth.worker. No email, CRM or Sheets write paths."""
import argparse
import json
import os
import re
import time
import uuid
import hashlib
from datetime import datetime, timezone
from .config import DEFAULT_DB, load_token, utcnow
from .github_client import GitHubClient, Deferred, BudgetReached, APIError
from .queries import build_queries, split_window
from .scoring import assess, AGENTS, GTM, TECH
from .store import Store
from .postgres_store import LeaseLost


def default_config(**overrides):
    return {**dict(target_profiles=750, max_candidates=1000, max_requests=6000,
                   repositories_per_query=10, max_repositories=240, activity_days=180,
                   contributor_pages=2, stargazer_repositories=10, stargazer_pages=1,
                   enrich_own_repositories=True, profile_readme=True,
                   countries=[], prioritize_india=True), **overrides}


class Worker:
    def __init__(self, store, run_id, client):
        self.store, self.run_id, self.client = store, run_id, client
        self.config = json.loads(store.run(run_id)['config'])
        self.owner = str(uuid.uuid4())
        self.client.before_request = self.ensure_active

    def ensure_active(self):
        if not self.tick():
            raise LeaseLost('Worker stopped or paused before the next API request.')

    def acquire(self):
        with self.store.transaction() as db:
            run = db.execute('SELECT * FROM runs WHERE id=?', (self.run_id,)).fetchone()
            if run['state'] not in ('queued', 'running'):
                return False
            if run['worker_owner'] and run['lease_until'] > time.time():
                return False
            if db.execute('SELECT 1 FROM runs WHERE id!=? AND worker_owner IS NOT NULL AND lease_until>?',
                          (self.run_id, time.time())).fetchone():
                return False
            db.execute("UPDATE tasks SET state='pending' WHERE run_id=? AND state='running'", (self.run_id,))
            db.execute("UPDATE runs SET state='running',worker_owner=?,lease_until=?,heartbeat=? WHERE id=?",
                       (self.owner, time.time()+180, utcnow(), self.run_id))
        self.store.worker_identity = (self.run_id, self.owner)
        return True

    def tick(self):
        with self.store.transaction() as db:
            run = db.execute('SELECT state,worker_owner FROM runs WHERE id=?', (self.run_id,)).fetchone()
            if run['worker_owner'] != self.owner or run['state'] != 'running':
                return False
            db.execute('UPDATE runs SET lease_until=?,heartbeat=?,updated_at=? WHERE id=?',
                       (time.time()+180, utcnow(), utcnow(), self.run_id))
            return True

    def run(self, max_steps=None):
        if not self.acquire():
            return
        steps = 0
        try:
            while self.tick():
                stats = self.store.stats(self.run_id)
                if stats['enriched'] >= self.config['target_profiles']:
                    self._finish('pilot_complete')
                    break
                if max_steps is not None and steps >= max_steps:
                    break
                with self.store.transaction() as db:
                    task = db.execute('''SELECT * FROM tasks WHERE run_id=? AND state='pending' AND available_at<=?
                      ORDER BY CASE kind WHEN 'search' THEN 0 WHEN 'repository' THEN 1
                      WHEN 'contributors' THEN 2 WHEN 'stars' THEN 3 ELSE 4 END,
                      CASE WHEN kind='search' THEN json_extract(payload,'$.start') ELSE '' END DESC,id LIMIT 1''',
                                      (self.run_id, time.time())).fetchone()
                    if task:
                        task = dict(task)
                        db.execute("UPDATE tasks SET state='running',attempts=attempts+1 WHERE id=?", (task['id'],))
                if not task:
                    pending = stats['tasks'].get('pending', 0)
                    if pending:
                        time.sleep(1)  # Short waits preserve pause/cancel responsiveness.
                        continue
                    self._finish('completed_with_errors' if stats['tasks'].get('failed') else 'completed')
                    break
                started = time.monotonic()
                try:
                    # HTTP work outside transaction; downstream tasks and checkpoint commit atomically.
                    result = getattr(self, 'fetch_'+task['kind'])(json.loads(task['payload']))
                    with self.store.transaction() as db:
                        getattr(self, 'save_'+task['kind'])(db, json.loads(task['payload']), result)
                        db.execute("UPDATE tasks SET state='done',error='' WHERE id=?", (task['id'],))
                except LeaseLost:
                    raise
                except Deferred as exc:
                    self._defer(task, str(exc), exc.until, limit='rate' not in str(exc).lower() and 'budget' not in str(exc).lower())
                except BudgetReached as exc:
                    self._defer(task, str(exc), time.time(), limit=False)
                    self._finish('paused', str(exc))
                except Exception as exc:
                    # Never store request objects/headers or exception strings containing credentials.
                    message = str(exc) if isinstance(exc, APIError) else type(exc).__name__
                    self._defer(task, message, time.time()+min(300, 2**min(task['attempts']+1, 8)))
                finally:
                    with self.store.transaction() as db:
                        db.execute('UPDATE runs SET active_seconds=active_seconds+? WHERE id=?',
                                   (time.monotonic()-started, self.run_id))
                steps += 1
        except LeaseLost:
            pass  # The next owner resumes any uncommitted task from persistent storage.
        finally:
            self.store.worker_identity = None
            with self.store.transaction() as db:
                db.execute('UPDATE runs SET worker_owner=NULL,lease_until=0 WHERE id=? AND worker_owner=?',
                           (self.run_id, self.owner))

    def _finish(self, state, error=''):
        with self.store.transaction() as db:
            db.execute('UPDATE runs SET state=?,last_error=?,updated_at=? WHERE id=?',
                       (state, error, utcnow(), self.run_id))

    def _defer(self, task, message, until, limit=True):
        state = 'failed' if limit and task['attempts'] >= 4 else 'pending'
        with self.store.transaction() as db:
            db.execute('UPDATE tasks SET state=?,available_at=?,error=? WHERE id=?', (state, until, message, task['id']))
            db.execute('UPDATE runs SET last_error=? WHERE id=?', (message, self.run_id))

    def fetch_search(self, p):
        # Roots are capped across all child windows, not once per partition.
        saved = self.store.rows("SELECT count(*) n FROM tasks WHERE run_id=? AND kind='repository' AND json_extract(payload,'$.root')=?",
                                (self.run_id, p['root']))[0]['n']
        progress = self.store.rows('SELECT repository_count FROM query_progress WHERE run_id=? AND root=?', (self.run_id, p['root']))
        saved = max(saved, progress[0]['repository_count'] if progress else 0)
        if saved >= self.config['repositories_per_query']:
            return {'items': [], 'capped': True}
        q = f"{p['query']} created:{p['start']}..{p['end']}"
        return self.client.get('/search/repositories', {'q': q, 'sort': 'updated', 'order': 'desc',
                                                       'per_page': 100, 'page': p['page']}, ttl=3600) or {}

    def save_search(self, db, p, result):
        total = result.get('total_count', 0)
        if (total > 1000 or result.get('incomplete_results')) and not result.get('capped'):
            partitions = split_window(p)
            if not partitions:
                raise APIError('Search exceeds coverage on a single day; refine keywords/language before retry')
            for child in partitions:
                key = f"{p['root']}:{child['start']}:{child['end']}:{hashlib.sha256(child['query'].encode()).hexdigest()[:12]}:1"
                self.store.enqueue(db, self.run_id, 'search', key, child)
            return
        count = db.execute("SELECT count(*) FROM tasks WHERE run_id=? AND kind='repository' AND json_extract(payload,'$.root')=?",
                           (self.run_id, p['root'])).fetchone()[0]
        progress = db.execute('SELECT repository_count FROM query_progress WHERE run_id=? AND root=?', (self.run_id, p['root'])).fetchone()
        count = max(count, progress[0] if progress else 0)
        global_count = db.execute("SELECT count(*) FROM tasks WHERE run_id=? AND kind='repository'", (self.run_id,)).fetchone()[0]
        for repo in result.get('items', []):
            if count >= self.config['repositories_per_query'] or global_count >= self.config['max_repositories']:
                break
            if repo.get('fork') or repo.get('archived') or repo.get('private'):
                continue
            # Keep each category relationship when a repository matches multiple queries.
            key = f"{repo['id']}:{p['category']}"
            existed = db.execute("SELECT 1 FROM tasks WHERE run_id=? AND kind='repository' AND task_key=?", (self.run_id, key)).fetchone()
            self.store.enqueue(db, self.run_id, 'repository', key,
                               {'repo': repo, 'category': p['category'], 'root': p['root'], 'query': p['query']})
            count += 1
            if not existed:
                global_count += 1
        db.execute('INSERT INTO query_progress VALUES(?,?,?) ON CONFLICT(run_id,root) DO UPDATE SET repository_count=excluded.repository_count',
                   (self.run_id, p['root'], count))
        if len(result.get('items', [])) == 100 and p['page'] < 10 and count < self.config['repositories_per_query'] and global_count < self.config['max_repositories']:
            nxt = {**p, 'page': p['page']+1}
            self.store.enqueue(db, self.run_id, 'search', f"{p['root']}:{p['start']}:{p['end']}:{hashlib.sha256(p['query'].encode()).hexdigest()[:12]}:{nxt['page']}", nxt)

    def fetch_repository(self, p):
        return self.client.readme(p['repo']['full_name'])

    def save_repository(self, db, p, readme):
        repo = p['repo']
        self._repo(db, repo, readme)
        self.store.add_candidate(db, self.run_id, repo['owner'], repo, 'owner', p['category'],
                                 repo['html_url'], details={'query': p['query']})
        payload = {'repo': repo, 'category': p['category'], 'page': 1}
        self.store.enqueue(db, self.run_id, 'contributors', f"{repo['id']}:{p['category']}:1", payload)
        n = db.execute("SELECT count(*) FROM tasks WHERE run_id=? AND kind='stars'", (self.run_id,)).fetchone()[0]
        if repo.get('stargazers_count', 0) and n < self.config['stargazer_repositories']:
            # Small/new repositories first; select latest page from real count, not a 40k cap.
            payload = {**payload, 'page': max(1, (repo['stargazers_count']+99)//100), 'depth': 1}
            self.store.enqueue(db, self.run_id, 'stars', f"{repo['id']}:{payload['page']}", payload)

    def fetch_contributors(self, p):
        cutoff = (datetime.now(timezone.utc)-__import__('datetime').timedelta(days=self.config['activity_days'])).isoformat()
        return self.client.get(f"/repos/{p['repo']['full_name']}/commits",
                               {'since': cutoff, 'per_page': 100, 'page': p['page']}) or []

    def save_contributors(self, db, p, commits):
        for commit in commits:
            author = commit.get('author')
            if author:
                self.store.add_candidate(db, self.run_id, author, p['repo'], 'contributor', p['category'],
                                         commit.get('html_url', p['repo']['html_url']),
                                         commit.get('commit', {}).get('author', {}).get('date'),
                                         {'sha': commit.get('sha'), 'note': 'Commit email intentionally not extracted'})
        if len(commits) == 100 and p['page'] < self.config['contributor_pages']:
            nxt = {**p, 'page': p['page']+1}
            self.store.enqueue(db, self.run_id, 'contributors', f"{p['repo']['id']}:{p['category']}:{nxt['page']}", nxt)

    def fetch_stars(self, p):
        # Timestamped representation used by the existing stargazer engine.
        old = self.client.headers['Accept']
        self.client.headers['Accept'] = 'application/vnd.github.star+json'
        try:
            return self.client.get(f"/repos/{p['repo']['full_name']}/stargazers", {'per_page': 100, 'page': p['page']}) or []
        finally:
            self.client.headers['Accept'] = old

    def save_stars(self, db, p, stars):
        from .scoring import days_since
        cutoff = self.config['activity_days']
        for star in stars:
            age = days_since(star.get('starred_at'), datetime.now(timezone.utc))
            if age is not None and age <= cutoff:
                self.store.add_candidate(db, self.run_id, star.get('user'), p['repo'], 'stargazer',
                                         p['category'], p['repo']['html_url']+'/stargazers',
                                         details={'starred_at': star['starred_at']})
        if len(stars) and p['page'] > 1 and p['depth'] < self.config['stargazer_pages']:
            nxt = {**p, 'page': p['page']-1, 'depth': p['depth']+1}
            self.store.enqueue(db, self.run_id, 'stars', f"{p['repo']['id']}:{nxt['page']}", nxt)

    def fetch_profile(self, p):
        profile = self.client.get(f"/users/{p['login']}")
        if not profile:
            raise APIError('Public GitHub profile no longer available')
        if profile.get('id') != p['id']:
            raise APIError('GitHub identity changed; do not merge by recycled username')
        own = []
        if self.config['enrich_own_repositories']:
            repos = self.client.get(f"/users/{profile['login']}/repos", {'sort': 'pushed', 'type': 'owner', 'per_page': 10}) or []
            for repo in repos:
                text = ' '.join(str(x or '') for x in (repo.get('name'), repo.get('description'), ' '.join(repo.get('topics', []))))
                if not repo.get('fork') and not repo.get('archived') and not repo.get('private') and re.search(AGENTS+'|'+GTM+'|'+TECH, text, re.I):
                    own.append((repo, self.client.readme(repo['full_name'])))
                    break  # Bounded own-project verification, explicitly a sample.
        public_readme = ''
        if self.config['profile_readme'] and not profile.get('email'):
            public_readme = self.client.readme(profile['login']+'/'+profile['login'])
        return profile, own, public_readme

    def save_profile(self, db, p, result):
        profile, own, public_readme = result
        if profile.get('type') != 'User':
            raise APIError('Account is not an individual developer')
        for repo, readme in own:
            self._repo(db, repo, readme)
            self.store.add_candidate(db, self.run_id, profile, repo, 'owner', 'own_project', repo['html_url'])
        db.execute('UPDATE developers SET username=?,profile=?,enriched_at=? WHERE github_id=?',
                   (profile['login'], json.dumps(profile), utcnow(), profile['id']))
        db.execute('INSERT OR REPLACE INTO aliases VALUES(?,?)', (profile['login'], profile['id']))
        evidence = []
        for row in db.execute('SELECT e.*,r.data,r.readme FROM evidence e JOIN repositories r ON e.repo_id=r.github_id WHERE e.run_id=? AND e.github_id=?',
                              (self.run_id, profile['id'])):
            evidence.append({**dict(row), 'repo': json.loads(row['data'])})
        assessment = assess(profile, evidence, activity_days=self.config['activity_days'])
        db.execute('UPDATE run_developers SET score=?,priority=?,assessment=? WHERE run_id=? AND github_id=?',
                   (assessment['score'], assessment['priority'], json.dumps(assessment), self.run_id, profile['id']))
        profile_url = profile['html_url']
        if profile.get('email'):
            self._contact(db, profile['id'], 'email', profile['email'], profile_url, 'unknown')
        if profile.get('blog'):
            self._contact(db, profile['id'], 'website', profile['blog'], profile_url, 'unknown')
        if profile.get('twitter_username'):
            self._contact(db, profile['id'], 'social', 'https://x.com/'+profile['twitter_username'], profile_url, 'unknown')
        for text, source in [(profile.get('bio') or '', profile_url),
                              (public_readme, profile_url+'/'+profile['login']+'/blob/HEAD/README.md')]:
            preference = 'do not contact' if re.search(r'(no (?:unsolicited|cold) (?:emails?|messages?)|do not contact)', text, re.I) else 'unknown'
            # README contacts need an explicit contact/mailto context; dependency author emails are excluded.
            for line in text.splitlines():
                if source == profile_url or re.search(r'mailto:|contact|reach me|email me', line, re.I):
                    for email in re.findall(r'[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}', line, re.I):
                        if 'noreply' not in email.lower():
                            self._contact(db, profile['id'], 'email', email, source, preference)
                for link in re.findall(r'https?://(?:www\.)?linkedin\.com/in/[^\s<>\)\]"?]+', line, re.I):
                    self._contact(db, profile['id'], 'linkedin', link, source, preference)
            if preference == 'do not contact':
                db.execute('INSERT OR REPLACE INTO suppressions VALUES(?,?,?)',
                           ('github:'+str(profile['id']), 'Published contact preference', utcnow()))

    @staticmethod
    def _contact(db, uid, kind, value, source, preference):
        db.execute('INSERT OR REPLACE INTO contacts VALUES(?,?,?,?,?,?)', (uid, kind, value, source, preference, utcnow()))

    @staticmethod
    def _repo(db, repo, readme):
        db.execute('INSERT INTO repositories(github_id,full_name,data,readme,fetched_at) VALUES(?,?,?,?,?) '
                   'ON CONFLICT(github_id) DO UPDATE SET data=excluded.data,readme=CASE WHEN excluded.readme!=\'\' THEN excluded.readme ELSE repositories.readme END,fetched_at=excluded.fetched_at',
                   (repo['id'], repo['full_name'], json.dumps(repo), readme, utcnow()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=str(DEFAULT_DB))
    parser.add_argument('--run', type=int)
    parser.add_argument('--create', action='store_true')
    parser.add_argument('--target', type=int, default=750)
    parser.add_argument('--max-requests', type=int, default=6000)
    parser.add_argument('--backend', choices=['sqlite', 'postgres'], default=None)
    args = parser.parse_args()
    from .settings import open_store
    store = open_store(local_path=args.db, backend=args.backend)
    run_id = args.run
    if args.create:
        if not 1 <= args.target <= 50000:
            parser.error('Target must be 1–50000')
        run_id = store.create_run(default_config(target_profiles=args.target, max_candidates=max(1000, args.target),
                                                max_requests=args.max_requests), build_queries())
        print(json.dumps({'created_run': run_id}), flush=True)
    if not run_id:
        parser.error('Use --run ID or --create')
    try:
        token = load_token()
    except RuntimeError as exc:
        print(str(exc), flush=True)
        raise SystemExit(2) from None
    config = json.loads(store.run(run_id)['config'])
    client = GitHubClient(token, store, run_id, max_requests=config['max_requests'])
    Worker(store, run_id, client).run()
    print(json.dumps(store.stats(run_id)), flush=True)


if __name__ == '__main__':
    main()
