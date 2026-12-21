"""Paced GitHub REST reads with durable per-token cooldowns and a shared run cap."""
import base64
import hashlib
import json
import threading
import time
import requests
from .config import utcnow, load_tokens, normalize_tokens


class Deferred(Exception):
    def __init__(self, message, until):
        super().__init__(message)
        self.until = until


class BudgetReached(Exception):
    pass


class APIError(Exception):
    pass


class GitHubClient:
    def __init__(self, token, store, run_id, max_requests=6000, interval=None,
                 session=None, clock=time.time, sleep=time.sleep):
        self.store, self.run_id = store, run_id
        self.tokens = normalize_tokens(token) if token is not None else load_tokens()
        if not self.tokens:
            raise ValueError('At least one GitHub token is required.')
        default_interval = 0.35 if len(self.tokens) > 1 else 0.6
        self.max_requests = max_requests
        self.interval = default_interval if interval is None else max(0, interval)
        # Opaque, stable identifiers allow cooldown recovery without storing tokens.
        self.token_ids = [hashlib.sha256(value.encode()).hexdigest()[:24] for value in self.tokens]
        self._lock = threading.Lock()
        self.next_token = 0
        self.disabled_tokens = set()
        self.token_last_request = [0.0] * len(self.tokens)
        self.token_intervals = [self.interval] * len(self.tokens)
        self.session = session
        self._local = threading.local()
        self.headers = {'Accept': 'application/vnd.github+json',
                        'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'Zynd-Hackathon-Discovery/1.0'}
        self.clock, self.sleep, self.last_request = clock, sleep, 0
        self.responses_since_prune = 0
        self.before_request = None
        self.memory_cache = {}

    def _session(self):
        if self.session is not None:
            return self.session
        sess = getattr(self._local, 'session', None)
        if sess is None:
            sess = requests.Session()
            self._local.session = sess
        return sess

    def _reserve_token_slot(self, index):
        with self._lock:
            now = self.clock()
            interval = self.token_intervals[index]
            scheduled = max(now, self.token_last_request[index] + interval)
            self.token_last_request[index] = scheduled
            self.last_request = scheduled
            delay = scheduled - now
        if delay > 0:
            self.sleep(delay)

    def _adapt_token_pacing(self, index, headers, rate_limited=False):
        raw_remaining = headers.get('X-RateLimit-Remaining')
        try:
            remaining = int(raw_remaining) if raw_remaining is not None else None
        except (TypeError, ValueError):
            remaining = None
        with self._lock:
            current = self.token_intervals[index]
            if rate_limited:
                self.token_intervals[index] = min(5.0, max(current * 2.0, 1.5))
            elif remaining is not None and remaining < 100:
                self.token_intervals[index] = min(5.0, max(current * 1.5, 1.0))
            elif remaining is not None and remaining >= 100 and current != self.interval:
                self.token_intervals[index] = self.interval

    def get(self, path, params=None, ttl=86400):
        if self.before_request:
            self.before_request()
        if not path.startswith('/') or path.startswith('//'):
            raise ValueError('Only GitHub REST paths are allowed')
        url = requests.Request('GET', 'https://api.github.com'+path, params=params).prepare().url
        now = self.clock()
        persistent_cache = getattr(self.store, 'cache_responses', True)
        if persistent_cache:
            cached = self.store.rows('SELECT * FROM cache WHERE url=?', (url,))
        else:
            with self._lock:
                cached = [self.memory_cache[url]] if url in self.memory_cache else []
        if cached and cached[0]['expires_at'] > now:
            with self.store.transaction() as db:
                db.execute('UPDATE runs SET cache_hits=cache_hits+1 WHERE id=?', (self.run_id,))
            return json.loads(cached[0]['body'])
        resource = 'search' if path.startswith('/search/') else 'core'
        denied = set()
        attempts = 0
        while True:
            index = self._available_token(resource, denied)
            if attempts and self.before_request:
                self.before_request()
            self._reserve_token_slot(index)
            # Shared conservative search pacing is retained across the pool.
            if resource == 'search':
                recent = self.store.rows("SELECT count(*) n FROM api_log WHERE path LIKE '/search/%' AND observed_at>?",
                                         (__import__('datetime').datetime.fromtimestamp(self.clock()-60,
                                          __import__('datetime').timezone.utc).isoformat(),))[0]['n']
                if recent >= 25:
                    raise Deferred('Search minute budget', self.clock()+60)
            with self.store.transaction() as db:
                used = db.execute('SELECT request_count FROM runs WHERE id=?', (self.run_id,)).fetchone()[0]
                if used >= self.max_requests:
                    raise BudgetReached('Configured API request cap reached')
                db.execute('UPDATE runs SET request_count=request_count+1 WHERE id=?', (self.run_id,))
            with self._lock:
                headers = {**self.headers, 'Authorization': 'Bearer '+self.tokens[index]}
            if cached and cached[0]['etag']:
                headers['If-None-Match'] = cached[0]['etag']
            start = self.clock()
            attempts += 1
            try:
                response = self._session().get(url, headers=headers, timeout=(10, 30))
            except requests.RequestException:
                self._log(path, 0, self.clock()-start, {})
                raise Deferred('GitHub network failure', self.clock()+30) from None
            self._log(path, response.status_code, self.clock()-start, response.headers)
            status = response.status_code
            if status in (403, 429):
                limited = status == 429 or response.headers.get('X-RateLimit-Remaining') == '0'
                limited = limited or 'rate limit' in response.text.lower() or 'Retry-After' in response.headers
                if limited:
                    scope = resource if response.headers.get('X-RateLimit-Remaining') == '0' else 'all'
                    self._adapt_token_pacing(index, response.headers, rate_limited=True)
                    self._cool_token(index, scope, response.headers)
                else:
                    denied.add(index)  # Permission errors are scoped to this request.
                continue
            if status == 401:
                with self._lock:
                    self.disabled_tokens.add(index)
                continue
            self._adapt_token_pacing(index, response.headers, rate_limited=False)
            if response.headers.get('X-RateLimit-Remaining') == '0':
                self._cool_token(index, resource, response.headers)
            break
        if status >= 500:
            raise Deferred(f'GitHub transient server error ({status})', self.clock()+30)
        if status == 304 and cached:
            data = json.loads(cached[0]['body'])
        elif status in (404, 409):
            data = None
        elif status == 200:
            try:
                data = response.json()
            except ValueError:
                raise Deferred('GitHub returned invalid JSON', self.clock()+30) from None
        else:
            raise APIError(f'GitHub request failed ({status})')
        if path.endswith('/commits') and isinstance(data, list):
            # Preserve public commit-author identity and email metadata for contact enrichment.
            def _slim_commit(item):
                commit_author = ((item.get('commit') or {}).get('author') or {})
                return {
                    'author': item.get('author'),
                    'sha': item.get('sha'),
                    'html_url': item.get('html_url'),
                    'commit': {'author': {
                        'name': commit_author.get('name'),
                        'email': commit_author.get('email'),
                        'date': commit_author.get('date'),
                    }},
                }
            data = [_slim_commit(item) for item in data]
        if persistent_cache:
            with self.store.transaction() as db:
                db.execute('INSERT OR REPLACE INTO cache VALUES(?,?,?,?)',
                           (url, json.dumps(data), response.headers.get('ETag'), self.clock()+ttl))
        else:
            with self._lock:
                self.memory_cache[url] = {'body': json.dumps(data), 'etag': response.headers.get('ETag'), 'expires_at': self.clock()+ttl}
                while len(self.memory_cache) > 64:
                    self.memory_cache.pop(next(iter(self.memory_cache)))
        should_prune = False
        with self._lock:
            self.responses_since_prune += 1
            if self.responses_since_prune >= 100:
                self.responses_since_prune = 0
                should_prune = True
        if should_prune:
            self.store.prune_cache()
        return data

    def _available_token(self, resource, denied):
        keys = ['rate:'+resource]
        for token_id in self.token_ids:
            keys.extend((f'rate:token:{token_id}:{resource}', f'rate:token:{token_id}:all'))
        placeholders = ','.join('?' for _ in keys)
        with self._lock:
            cooldowns = {row['url']: row['expires_at'] for row in self.store.rows(
                f'SELECT url,expires_at FROM cache WHERE url IN ({placeholders})', tuple(keys))}
            waiting = []
            for offset in range(len(self.tokens)):
                index = (self.next_token+offset) % len(self.tokens)
                if index in self.disabled_tokens or index in denied:
                    continue
                token_id = self.token_ids[index]
                until = max(cooldowns.get('rate:'+resource, 0),
                            cooldowns.get(f'rate:token:{token_id}:{resource}', 0),
                            cooldowns.get(f'rate:token:{token_id}:all', 0))
                if until > self.clock():
                    waiting.append(until)
                    continue
                self.next_token = (index+1) % len(self.tokens)
                return index
        if waiting:
            raise Deferred('GitHub rate limit: configured tokens are cooling down', min(waiting))
        if denied:
            raise APIError('GitHub denied access (403) for the configured token pool')
        raise BudgetReached('GitHub rejected the credentials (401); update them before resuming')

    def _cool_token(self, index, resource, headers):
        def number(value, default):
            try:
                return float(value)
            except (TypeError, ValueError):
                return default
        until = self.clock()+max(60, number(headers.get('Retry-After'), 60))
        if headers.get('X-RateLimit-Remaining') == '0':
            until = max(until, number(headers.get('X-RateLimit-Reset'), until)+2)
        key = f'rate:token:{self.token_ids[index]}:{resource}'
        with self.store.transaction() as db:
            db.execute('INSERT OR REPLACE INTO cache VALUES(?,?,?,?)', (key, '{}', None, until))

    def _log(self, path, status, elapsed, headers):
        with self.store.transaction() as db:
            db.execute('INSERT INTO api_log(run_id,path,status,elapsed,observed_at,remaining,reset_at) VALUES(?,?,?,?,?,?,?)',
                       (self.run_id, path, status, elapsed, utcnow(),
                        headers.get('X-RateLimit-Remaining'), headers.get('X-RateLimit-Reset')))

    def readme(self, repo):
        data = self.get(f'/repos/{repo}/readme')
        if not data:
            return ''
        try:
            return base64.b64decode(data.get('content', '')).decode('utf-8', errors='replace')[:50000]
        except (ValueError, TypeError):
            return ''
