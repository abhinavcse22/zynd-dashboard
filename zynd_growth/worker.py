"""Run with python -m zynd_growth.worker. No email, CRM or Sheets write paths."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import time
import uuid
import hashlib
from datetime import datetime, timezone
from .config import DEFAULT_DB, load_tokens, utcnow
from .github_client import GitHubClient, Deferred, BudgetReached, APIError
from .queries import build_queries, split_window
from .scoring import assess, AGENTS, GTM, TECH, days_since, is_reference_repository
from .store import Store
from .postgres_store import LeaseLost


EMAIL_FULL_RE = re.compile(r'^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$')
EMAIL_FIND_RE = re.compile(r'[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}', re.I)
LINKEDIN_FIND_RE = re.compile(r'https?://(?:www\.)?linkedin\.com/in/[^\s<>\)\]"?\'`,;]+', re.I)
X_URL_FIND_RE = re.compile(r'https?://(?:www\.)?(?:twitter\.com|x\.com)/([A-Za-z0-9_]{1,15})(?![A-Za-z0-9_])', re.I)
X_HANDLE_FIND_RE = re.compile(r'(?<![A-Za-z0-9._%+\-/])@([A-Za-z0-9_]{2,15})(?![A-Za-z0-9_/\-.])')
URL_FIND_RE = re.compile(r'https?://[^\s<>\)\]"' + "'" + r'`,;]+', re.I)
RESERVED_X_PATHS = {
    'home', 'explore', 'search', 'hashtag', 'intent', 'share', 'i',
    'status', 'settings', 'notifications', 'messages', 'compose', 'login', 'signup',
}
IGNORED_WEBSITE_HOSTS = (
    'github.com', 'githubusercontent.com', 'api.github.com', 'raw.githubusercontent.com',
    'linkedin.com', 'x.com', 'twitter.com', 'shields.io', 'img.shields.io',
    'badge.fury.io', 'codecov.io', 'coveralls.io', 'travis-ci.org', 'circleci.com',
    'github-readme-stats', 'komarev.com', 'visitor-badge', 'star-history.com',
    'contrib.rocks', 'skillicons.dev', 'w3.org', 'schema.org', 'example.com', 'localhost',
)
IGNORED_ASSET_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp', '.ico', '.pdf', '.zip')
NO_CONTACT_RE = re.compile(r'(no (?:unsolicited|cold) (?:emails?|messages?)|do not contact)', re.I)


BLOCKED_EMAIL_DOMAINS = (
    'example.com',
    'example.org',
    'example.net',
    'localhost',
    'company.com',
    'yourdomain.com',
    'test.com',
    'iam.gserviceaccount.com',
)
BLOCKED_EMAIL_LOCAL_PARTS = frozenset({
    'info', 'admin', 'administrator', 'support', 'help', 'hello', 'hi', 'hey',
    'contact', 'team', 'sales', 'marketing', 'hr', 'jobs', 'careers',
    'security', 'privacy', 'legal', 'billing', 'office', 'webmaster',
    'postmaster', 'hostmaster', 'abuse', 'press', 'media', 'founders',
    'root', 'dev', 'ops', 'eng', 'tech', 'mail', 'newsletter', 'bot',
    'noreply', 'no-reply', 'donotreply',
})
ESSENTIAL_PROFILE_FIELDS = (
    'id', 'login', 'name', 'bio', 'company', 'location', 'blog', 'email',
    'twitter_username', 'followers', 'following', 'public_repos', 'html_url',
    'type', 'created_at', 'updated_at',
)


def slim_profile(profile):
    """Retain only essential developer profile fields for compact Postgres storage."""
    if not isinstance(profile, dict):
        return {}
    return {key: profile[key] for key in ESSENTIAL_PROFILE_FIELDS if key in profile}


def normalize_public_email(value):
    """Shared validator for all public email enrichment layers (Substack-safe)."""
    if not isinstance(value, str):
        return None
    email = value.strip().lower()
    if not email:
        return None
    if ('noreply' in email
            or 'users.noreply.github.com' in email
            or 'bot@' in email
            or '[bot]' in email):
        return None
    if not EMAIL_FULL_RE.fullmatch(email):
        return None
    local, _, domain = email.partition('@')
    if local in BLOCKED_EMAIL_LOCAL_PARTS:
        return None
    if any(domain == blocked or domain.endswith('.'+blocked) for blocked in BLOCKED_EMAIL_DOMAINS) or 'localhost' in domain:
        return None
    return email


def _clean_url(raw):
    return raw.strip().rstrip('.,;:!?)/')


def _is_website_candidate(url):
    lower = url.lower()
    if any(lower.split('?', 1)[0].split('#', 1)[0].endswith(ext) for ext in IGNORED_ASSET_EXTENSIONS):
        return False
    host = lower.split('://', 1)[-1].split('/', 1)[0].split('?', 1)[0].split(':', 1)[0]
    if host.startswith('www.'):
        host = host[4:]
    return not any(host == blocked or host.endswith('.'+blocked) or blocked in host for blocked in IGNORED_WEBSITE_HOSTS)


def _author_matches_user(author_name, login, profile_name, author_login=None):
    login_l = (login or '').strip().lower()
    if author_login and author_login.strip().lower() == login_l:
        return True
    author_l = (author_name or '').strip().lower()
    if not author_l:
        return False
    candidates = {login_l}
    if profile_name:
        candidates.add(profile_name.strip().lower())
    candidates.discard('')
    return author_l in candidates


def _extract_repo_commit_emails(own_commits, login, profile_name):
    found = []
    for repo, commits in own_commits or []:
        repo_url = repo.get('html_url') or ''
        for commit in commits or []:
            commit_author = ((commit.get('commit') or {}).get('author') or {})
            author_login = (commit.get('author') or {}).get('login')
            if author_login and author_login.strip().lower() != (login or '').strip().lower():
                continue
            if not author_login and not _author_matches_user(commit_author.get('name'), login, profile_name):
                continue
            email = normalize_public_email(commit_author.get('email'))
            if not email:
                continue
            sha = commit.get('sha') or ''
            source_url = commit.get('html_url') or (f'{repo_url}/commit/{sha}' if repo_url and sha else repo_url)
            found.append((email, source_url))
    return found


def extract_text_contacts(text, is_bio=False):
    """Extract emails, LinkedIn URLs, X/Twitter handles, and websites from bio/README text."""
    emails, linkedin, socials, websites = [], [], [], []
    if not text:
        return emails, linkedin, socials, websites
    for match in EMAIL_FIND_RE.findall(text):
        normalized = normalize_public_email(match)
        if normalized:
            emails.append(normalized)
    for match in LINKEDIN_FIND_RE.findall(text):
        linkedin.append(_clean_url(match))
    for handle in X_URL_FIND_RE.findall(text):
        if handle.lower() not in RESERVED_X_PATHS:
            socials.append(f'https://x.com/{handle.lower()}')
    for line in text.splitlines():
        if is_bio or re.search(r'(?:twitter|x\.com|follow|reach me|dm me|\bx:)', line, re.I):
            for handle in X_HANDLE_FIND_RE.findall(line):
                if handle.lower() not in RESERVED_X_PATHS:
                    socials.append(f'https://x.com/{handle.lower()}')
    for match in URL_FIND_RE.findall(text):
        url = _clean_url(match)
        if _is_website_candidate(url):
            websites.append(url)
    return emails, linkedin, socials, websites


def requeue_missing_contacts(store, run_id, min_score=25):
    """Re-queue profile tasks (resetting attempts=0) for enriched developers missing an email."""
    with store.transaction() as db:
        rows = db.execute('''SELECT d.github_id, d.username
            FROM run_developers rd
            JOIN developers d USING(github_id)
            WHERE rd.run_id=?
              AND rd.assessment!='{}'
              AND rd.score>=?
              AND NOT EXISTS (
                  SELECT 1 FROM contacts c
                  WHERE c.github_id=d.github_id AND c.kind='email' AND c.value!=''
              )''', (run_id, min_score)).fetchall()
        for row in rows:
            payload = json.dumps({'id': row['github_id'], 'login': row['username'], 'reenrich': True})
            task_key = str(row['github_id'])
            db.execute('INSERT OR IGNORE INTO tasks(run_id,kind,task_key,payload) VALUES(?,?,?,?)',
                       (run_id, 'profile', task_key, payload))
            db.execute("""UPDATE tasks
                SET payload=?, state='pending', attempts=0, available_at=0, error=''
                WHERE run_id=? AND kind='profile' AND task_key=?""",
                       (payload, run_id, task_key))
        return len(rows)


def default_config(**overrides):
    return {**dict(target_profiles=750, max_candidates=1000, max_requests=6000,
                   repositories_per_query=15, max_repositories=240, activity_days=180,
                   contributor_pages=2, stargazer_repositories=10, stargazer_pages=1,
                   enrich_own_repositories=True, profile_readme=True,
                   countries=[], prioritize_india=True, max_candidates_per_repo=40,
                   profile_concurrency=None, user_search_pages=6), **overrides}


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

    def _profile_concurrency(self):
        configured = self.config.get('profile_concurrency')
        if configured:
            return max(1, int(configured))
        token_count = len(getattr(self.client, 'tokens', []) or [])
        return min(12, max(4, token_count * 4))

    def _run_profile_batch(self, batch):
        started = time.monotonic()
        results = []
        if len(batch) == 1:
            task = batch[0]
            try:
                results.append((task, self.fetch_profile(json.loads(task['payload'])), None))
            except Exception as exc:
                results.append((task, None, exc))
        else:
            with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                futures = {pool.submit(self.fetch_profile, json.loads(task['payload'])): task for task in batch}
                for future in as_completed(futures):
                    task = futures[future]
                    try:
                        results.append((task, future.result(), None))
                    except Exception as exc:
                        results.append((task, None, exc))
        lease_lost = False
        budget_error = None
        for task, result, exc in results:
            if exc is None:
                try:
                    with self.store.transaction() as db:
                        self.save_profile(db, json.loads(task['payload']), result)
                        db.execute("UPDATE tasks SET state='done',error='' WHERE id=?", (task['id'],))
                except LeaseLost:
                    lease_lost = True
                except Exception as save_exc:
                    message = str(save_exc) if isinstance(save_exc, APIError) else type(save_exc).__name__
                    self._defer(task, message, time.time()+min(300, 2**min(task['attempts']+1, 8)))
            elif isinstance(exc, LeaseLost):
                lease_lost = True
            elif isinstance(exc, Deferred):
                self._defer(task, str(exc), exc.until, limit='rate' not in str(exc).lower() and 'budget' not in str(exc).lower())
            elif isinstance(exc, BudgetReached):
                self._defer(task, str(exc), time.time(), limit=False)
                budget_error = str(exc)
            else:
                # Never store request objects/headers or exception strings containing credentials.
                message = str(exc) if isinstance(exc, APIError) else type(exc).__name__
                self._defer(task, message, time.time()+min(300, 2**min(task['attempts']+1, 8)))
        with self.store.transaction() as db:
            db.execute('UPDATE runs SET active_seconds=active_seconds+? WHERE id=?',
                       (time.monotonic()-started, self.run_id))
        if budget_error:
            self._finish('paused', budget_error)
        if lease_lost:
            raise LeaseLost('Worker stopped or paused during profile batch.')

    def run(self, max_steps=None):
        if not self.acquire():
            return
        steps = 0
        try:
            while self.tick():
                stats = self.store.stats(self.run_id)
                at_target = stats['enriched'] >= self.config['target_profiles']
                if max_steps is not None and steps >= max_steps and not at_target:
                    break
                remaining_steps = None if max_steps is None else max(0, max_steps - steps)
                concurrency = self._profile_concurrency()
                finish_pilot = False
                batch = []
                with self.store.transaction() as db:
                    ready_at = time.time()
                    if at_target:
                        # Allow explicitly re-queued contact re-enrichment tasks to finish at target_profiles.
                        profile_rows = db.execute(
                            "SELECT * FROM tasks WHERE run_id=? AND kind='profile' AND state='pending' ORDER BY id",
                            (self.run_id,)).fetchall()
                        reenrich_rows = [dict(r) for r in profile_rows if json.loads(r['payload']).get('reenrich')]
                        if not reenrich_rows:
                            finish_pilot = True
                        elif remaining_steps == 0:
                            pass
                        else:
                            limit = concurrency if remaining_steps is None else min(concurrency, remaining_steps)
                            batch = [r for r in reenrich_rows if r['available_at'] <= ready_at][:limit]
                    else:
                        pending_profiles = db.execute("SELECT count(*) FROM tasks WHERE run_id=? AND kind='profile' AND state='pending' AND available_at<=?",
                                                      (self.run_id, ready_at)).fetchone()[0]
                        first = db.execute('''SELECT * FROM tasks WHERE run_id=? AND state='pending' AND available_at<=?
                          ORDER BY CASE WHEN kind='profile' AND ? THEN 0 WHEN kind='search' THEN 1
                          WHEN kind='user_search' THEN 1 WHEN kind='repository' THEN 2 WHEN kind='contributors' THEN 3
                          WHEN kind='profile' THEN 4 WHEN kind='stars' THEN 5 ELSE 6 END,
                          CASE WHEN kind='search' THEN json_extract(payload,'$.start') ELSE '' END DESC,id LIMIT 1''',
                                           (self.run_id, ready_at, pending_profiles > 50)).fetchone()
                        if first:
                            first = dict(first)
                            if first['kind'] == 'profile':
                                room = max(1, self.config['target_profiles'] - stats['enriched'])
                                limit = min(concurrency, room)
                                if remaining_steps is not None:
                                    limit = min(limit, remaining_steps)
                                if limit > 1:
                                    batch = [dict(r) for r in db.execute(
                                        "SELECT * FROM tasks WHERE run_id=? AND kind='profile' AND state='pending' AND available_at<=? ORDER BY id LIMIT ?",
                                        (self.run_id, ready_at, limit)).fetchall()]
                                else:
                                    batch = [first]
                            else:
                                batch = [first]
                    for item in batch:
                        db.execute("UPDATE tasks SET state='running',attempts=attempts+1 WHERE id=?", (item['id'],))
                if finish_pilot:
                    self._finish('pilot_complete')
                    break
                if at_target and not batch and remaining_steps == 0:
                    break
                if not batch:
                    pending = stats['tasks'].get('pending', 0)
                    if pending:
                        time.sleep(1)  # Short waits preserve pause/cancel responsiveness.
                        continue
                    self._finish('completed_with_errors' if stats['tasks'].get('failed') else 'completed')
                    break
                if batch[0]['kind'] == 'profile':
                    self._run_profile_batch(batch)
                    steps += len(batch)
                    continue
                task = batch[0]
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
        q = p['query'] if 'created:' in p['query'] else f"{p['query']} created:{p['start']}..{p['end']}"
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
        if 'repo' in p:
            repo = p['repo']
        else:
            full_name = p['repo_full_name']
            try:
                repo = self.client.get(f'/repos/{full_name}')
            except APIError:
                return {'repo': None, 'readme': '', 'contributors': [], 'forks': []}
        if not repo:
            return {'repo': None, 'readme': '', 'contributors': [], 'forks': []}
        try:
            readme = self.client.readme(repo['full_name'])
        except APIError:
            readme = ''
        limit = max(1, int(self.config.get('max_candidates_per_repo', 40)))
        max_pages = min(10, (limit + 99) // 100)
        contributors, forks = [], []
        if not repo.get('fork') and not repo.get('archived') and not repo.get('private'):
            for page in range(1, max_pages + 1):
                try:
                    batch = self.client.get(f"/repos/{repo['full_name']}/contributors",
                                            {'per_page': 100, 'page': page}) or []
                except APIError:
                    break
                if not batch:
                    break
                contributors.extend(batch)
                if len(contributors) >= limit or len(batch) < 100:
                    break
            for page in range(1, max_pages + 1):
                try:
                    batch = self.client.get(f"/repos/{repo['full_name']}/forks",
                                            {'sort': 'newest', 'per_page': 100, 'page': page}) or []
                except APIError:
                    break
                if not batch:
                    break
                forks.extend(batch)
                if len(forks) >= limit or len(batch) < 100:
                    break
        return {'repo': repo, 'readme': readme, 'contributors': contributors, 'forks': forks}

    def save_repository(self, db, p, result):
        if isinstance(result, dict):
            repo = result.get('repo') or p.get('repo')
            readme = result.get('readme') or ''
            contributors = result.get('contributors') or []
            forks = result.get('forks') or []
        else:
            repo = p.get('repo')
            readme = result or ''
            contributors, forks = [], []
        if not repo:
            return
        self._repo(db, repo, readme)
        query_label = str(p.get('query', ''))
        seeded = query_label.startswith('seed:')
        self.store.add_candidate(db, self.run_id, repo['owner'], repo, 'owner', p['category'],
                                 repo['html_url'], details={'query': query_label})
        if not seeded and is_reference_repository(repo):
            return
        for user in contributors:
            if user and not self._repo_full(db, repo['id']):
                self.store.add_candidate(db, self.run_id, user, repo, 'contributor', p['category'],
                                         user.get('html_url') or repo['html_url'],
                                         details={'query': query_label, 'source': 'contributors'})
        for fork in forks:
            owner = (fork or {}).get('owner')
            if owner and not self._repo_full(db, repo['id']):
                self.store.add_candidate(db, self.run_id, owner, repo, 'forker', p['category'],
                                         fork.get('html_url') or repo['html_url'],
                                         fork.get('created_at'),
                                         details={'query': query_label, 'source': 'forks'})
        if self._repo_full(db, repo['id']):
            return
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
        if (len(commits) == 100 and p['page'] < self.config['contributor_pages']
                and not self._repo_full(db, p['repo']['id'])):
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
        if (len(stars) and p['page'] > 1 and p['depth'] < self.config['stargazer_pages']
                and not self._repo_full(db, p['repo']['id'])):
            nxt = {**p, 'page': p['page']-1, 'depth': p['depth']+1}
            self.store.enqueue(db, self.run_id, 'stars', f"{p['repo']['id']}:{nxt['page']}", nxt)

    def fetch_user_search(self, p):
        params = {
            'q': p['query'],
            'sort': p.get('sort', 'repositories'),
            'order': p.get('order', 'desc'),
            'per_page': 100,
            'page': int(p.get('page', 1)),
        }
        return self.client.get('/search/users', params, ttl=3600) or {}

    def save_user_search(self, db, p, result):
        items = result.get('items') or []
        for user in items:
            if not user or user.get('type') not in (None, 'User') or '[bot]' in user.get('login', '').lower():
                continue
            uid = user.get('id')
            login = user.get('login')
            if not uid or not login:
                continue
            source_url = user.get('html_url') or f'https://github.com/{login}'
            # Negative synthetic repo_id avoids the per-repo candidate cap and skips fake repositories rows.
            self.store.add_candidate(
                db, self.run_id, user, {'id': -uid},
                'user_search', p.get('category', 'delhi_india_users'),
                source_url, details={'query': p['query']},
            )
        max_pages = min(10, int(self.config.get('user_search_pages', 3)))
        page = int(p.get('page', 1))
        if len(items) == 100 and page < max_pages:
            nxt = {**p, 'page': page + 1}
            self.store.enqueue(db, self.run_id, 'user_search', f"{p['root']}:{nxt['page']}", nxt)

    def fetch_profile(self, p):
        # Cross-run cache reuse: skip GitHub API completely if enriched within the last 30 days.
        if not p.get('reenrich'):
            cached_dev = self.store.rows(
                'SELECT profile, enriched_at FROM developers WHERE github_id=? AND enriched_at IS NOT NULL AND profile IS NOT NULL',
                (p['id'],),
            )
            if cached_dev:
                age = days_since(cached_dev[0]['enriched_at'], datetime.now(timezone.utc))
                if age is not None and age <= 30:
                    cached_profile = json.loads(cached_dev[0]['profile'] or '{}')
                    if cached_profile.get('id') == p['id']:
                        return {'cached': True, 'profile': cached_profile}
        profile = self.client.get(f"/users/{p['login']}")
        if not profile:
            raise APIError('Public GitHub profile no longer available')
        if profile.get('id') != p['id']:
            raise APIError('GitHub identity changed; do not merge by recycled username')
        login = profile['login']
        has_profile_email = bool(normalize_public_email(profile.get('email')))
        own = []
        repos = []
        if self.config['enrich_own_repositories'] or not has_profile_email:
            repos = self.client.get(f"/users/{login}/repos", {'sort': 'pushed', 'type': 'owner', 'per_page': 10}) or []
        # Smart pre-filter: only run deep commit/README mining for high-intent or hub candidates.
        prelim_evidence = [
            {'repo': r, 'readme': '', 'relationship': 'owner', 'source_url': r.get('html_url') or ''}
            for r in repos
        ]
        prelim = assess(profile, prelim_evidence, activity_days=self.config['activity_days'],
                        prioritize_india=self.config.get('prioritize_india', True))
        from_seed = bool(p.get('from_seed'))
        if not from_seed:
            seed_row = self.store.rows(
                "SELECT 1 FROM evidence WHERE run_id=? AND github_id=? AND details LIKE '%seed:%' LIMIT 1",
                (self.run_id, p['id']),
            )
            from_seed = bool(seed_row)
        location_l = str(profile.get('location') or '').lower()
        deep_enrich = (
            prelim['score'] >= 15
            or prelim['region_segment'] == 'delhi_ncr'
            or 'pune' in location_l
            or from_seed
        )
        if deep_enrich and self.config['enrich_own_repositories']:
            for repo in repos:
                text = ' '.join(str(x or '') for x in (repo.get('name'), repo.get('description'), ' '.join(repo.get('topics', []))))
                if not repo.get('fork') and not repo.get('archived') and not repo.get('private') and re.search(AGENTS+'|'+GTM+'|'+TECH, text, re.I):
                    own.append((repo, self.client.readme(repo['full_name'])))
                    break  # Bounded own-project verification, explicitly a sample.
        own_commits = []
        public_readme = ''
        if deep_enrich and not has_profile_email:
            # Layer 3: Up to top 2 recently pushed non-fork owned repos' commits (Layer 2 public events removed)
            non_fork = [r for r in repos if not r.get('fork') and not r.get('archived') and not r.get('private')][:2]
            for repo in non_fork:
                commits = self.client.get(f"/repos/{repo['full_name']}/commits", {'author': login, 'per_page': 5}) or []
                own_commits.append((repo, commits))
                if _extract_repo_commit_emails([(repo, commits)], login, profile.get('name')):
                    break
            # Layer 4: Profile README (project README is already fetched above if available)
            if self.config['profile_readme']:
                public_readme = self.client.readme(login+'/'+login)
        return profile, own, public_readme, own_commits

    def save_profile(self, db, p, result):
        if isinstance(result, dict) and result.get('cached'):
            profile = result['profile']
            if profile.get('type') != 'User':
                raise APIError('Account is not an individual developer')
            db.execute('INSERT OR REPLACE INTO aliases VALUES(?,?)', (profile['login'], profile['id']))
            evidence = []
            for row in db.execute('SELECT e.*,r.data,r.readme FROM evidence e JOIN repositories r ON e.repo_id=r.github_id WHERE e.run_id=? AND e.github_id=?',
                                  (self.run_id, profile['id'])):
                evidence.append({**dict(row), 'repo': json.loads(row['data'])})
            assessment = assess(profile, evidence, activity_days=self.config['activity_days'],
                                prioritize_india=self.config.get('prioritize_india', True))
            db.execute('UPDATE run_developers SET score=?,priority=?,assessment=? WHERE run_id=? AND github_id=?',
                       (assessment['score'], assessment['priority'], json.dumps(assessment), self.run_id, profile['id']))
            return
        if len(result) == 3:
            profile, own, public_readme = result
            own_commits = []
        elif len(result) == 4:
            profile, own, public_readme, own_commits = result
        else:
            profile, own, public_readme, _events, own_commits = result
        if profile.get('type') != 'User':
            raise APIError('Account is not an individual developer')
        for repo, readme in own:
            self._repo(db, repo, readme)
            self.store.add_candidate(db, self.run_id, profile, repo, 'owner', 'own_project', repo['html_url'])
        db.execute('UPDATE developers SET username=?,profile=?,enriched_at=? WHERE github_id=?',
                   (profile['login'], json.dumps(slim_profile(profile)), utcnow(), profile['id']))
        db.execute('INSERT OR REPLACE INTO aliases VALUES(?,?)', (profile['login'], profile['id']))
        evidence = []
        for row in db.execute('SELECT e.*,r.data,r.readme FROM evidence e JOIN repositories r ON e.repo_id=r.github_id WHERE e.run_id=? AND e.github_id=?',
                              (self.run_id, profile['id'])):
            evidence.append({**dict(row), 'repo': json.loads(row['data'])})
        assessment = assess(profile, evidence, activity_days=self.config['activity_days'],
                            prioritize_india=self.config.get('prioritize_india', True))
        db.execute('UPDATE run_developers SET score=?,priority=?,assessment=? WHERE run_id=? AND github_id=?',
                   (assessment['score'], assessment['priority'], json.dumps(assessment), self.run_id, profile['id']))
        profile_url = profile['html_url']
        uid = profile['id']
        login = profile['login']
        profile_name = profile.get('name')
        # Layer 1: GitHub Profile API fields
        profile_email = normalize_public_email(profile.get('email'))
        if profile_email:
            self._contact(db, uid, 'email', profile_email, profile_url, 'unknown', 'github_profile')
        if profile.get('blog'):
            self._contact(db, uid, 'website', profile['blog'], profile_url, 'unknown', 'github_profile')
        if profile.get('twitter_username'):
            handle = profile['twitter_username'].strip().lstrip('@').lower()
            if handle:
                self._contact(db, uid, 'social', 'https://x.com/'+handle, profile_url, 'unknown', 'github_profile')
        # Layer 3: Owned Repo Commits
        for email, source_url in _extract_repo_commit_emails(own_commits, login, profile_name):
            self._contact(db, uid, 'email', email, source_url, 'unknown', 'github_repo_commits')
        # Layer 4: Bio + Profile README + Top Owned Project README
        text_sources = [
            (profile.get('bio') or '', profile_url, 'github_profile', True),
            (public_readme, f'{profile_url}/{login}/blob/HEAD/README.md', 'github_profile_readme', False),
        ]
        if own:
            top_repo, top_readme = own[0]
            if top_readme:
                text_sources.append((top_readme, f"{top_repo['html_url']}/blob/HEAD/README.md", 'github_project_readme', False))
        for text, source_url, source_label, is_bio in text_sources:
            if not text:
                continue
            preference = 'do not contact' if NO_CONTACT_RE.search(text) else 'unknown'
            emails, linkedin_urls, social_urls, website_urls = extract_text_contacts(text, is_bio=is_bio)
            for email in emails:
                self._contact(db, uid, 'email', email, source_url, preference, source_label)
            for link in linkedin_urls:
                self._contact(db, uid, 'linkedin', link, source_url, preference, source_label)
            for social in social_urls:
                self._contact(db, uid, 'social', social, source_url, preference, source_label)
            for site in website_urls:
                self._contact(db, uid, 'website', site, source_url, preference, source_label)
            if preference == 'do not contact':
                db.execute('INSERT OR REPLACE INTO suppressions VALUES(?,?,?)',
                           ('github:'+str(uid), 'Published contact preference', utcnow()))

    @staticmethod
    def _contact(db, uid, kind, value, source, preference, source_label=None):
        if kind == 'email':
            value = normalize_public_email(value)
            if not value:
                return
        else:
            if not isinstance(value, str):
                return
            value = value.strip()
            if not value:
                return
        tagged_source = (f'{source_label}: {source}'
                         if source_label and not source.startswith(source_label+':')
                         else source)
        existing = db.execute(
            'SELECT value, source_url, preferences FROM contacts WHERE github_id=? AND kind=? AND lower(value)=? LIMIT 1',
            (uid, kind, value.lower()),
        ).fetchone()
        if existing:
            if preference == 'do not contact' and existing['preferences'] != 'do not contact':
                db.execute('UPDATE contacts SET preferences=? WHERE github_id=? AND kind=? AND value=? AND source_url=?',
                           (preference, uid, kind, existing['value'], existing['source_url']))
            return
        db.execute('INSERT OR REPLACE INTO contacts VALUES(?,?,?,?,?,?)',
                   (uid, kind, value, tagged_source, preference, utcnow()))

    def _repo_full(self, db, repo_id):
        return self.store.repository_at_capacity(db, self.run_id, repo_id,
                                                  self.config.get('max_candidates_per_repo', 25))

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
        tokens = load_tokens()
    except RuntimeError as exc:
        print(str(exc), flush=True)
        raise SystemExit(2) from None
    config = json.loads(store.run(run_id)['config'])
    client = GitHubClient(tokens, store, run_id, max_requests=config['max_requests'])
    Worker(store, run_id, client).run()
    print(json.dumps(store.stats(run_id)), flush=True)


if __name__ == '__main__':
    main()
