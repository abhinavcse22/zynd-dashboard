"""Read-only, paced GitHub REST client. One account budget, no token rotation."""
import base64
import json
import time
import requests
from .config import utcnow


class Deferred(Exception):
    def __init__(self, message, until):
        super().__init__(message)
        self.until = until


class BudgetReached(Exception):
    pass


class APIError(Exception):
    pass


class GitHubClient:
    def __init__(self, token, store, run_id, max_requests=6000, interval=1.25,
                 session=None, clock=time.time, sleep=time.sleep):
        self.store, self.run_id = store, run_id
        self.max_requests, self.interval = max_requests, max(0, interval)
        self.session = session or requests.Session()
        self.headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
                        'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'Zynd-Hackathon-Discovery/1.0'}
        self.clock, self.sleep, self.last_request = clock, sleep, 0
        self.responses_since_prune = 0
        self.before_request = None
        self.memory_cache = {}

    def get(self, path, params=None, ttl=86400):
        if self.before_request:
            self.before_request()
        if not path.startswith('/') or path.startswith('//'):
            raise ValueError('Only GitHub REST paths are allowed')
        url = requests.Request('GET', 'https://api.github.com'+path, params=params).prepare().url
        now = self.clock()
        persistent_cache = getattr(self.store, 'cache_responses', True)
        cached = self.store.rows('SELECT * FROM cache WHERE url=?', (url,)) if persistent_cache else ([self.memory_cache[url]] if url in self.memory_cache else [])
        if cached and cached[0]['expires_at'] > now:
            with self.store.transaction() as db:
                db.execute('UPDATE runs SET cache_hits=cache_hits+1 WHERE id=?', (self.run_id,))
            return json.loads(cached[0]['body'])
        resource = 'search' if path.startswith('/search/') else 'core'
        blocked = self.store.rows('SELECT expires_at FROM cache WHERE url=?', ('rate:'+resource,))
        if blocked and blocked[0]['expires_at'] > now:
            raise Deferred('GitHub rate budget is cooling down', blocked[0]['expires_at'])
        delay = max(0, self.interval-(now-self.last_request))
        if delay:
            self.sleep(delay)
        # Search requests also have a smaller, independent minute budget.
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
        headers = dict(self.headers)
        if cached and cached[0]['etag']:
            headers['If-None-Match'] = cached[0]['etag']
        start = self.clock()
        self.last_request = start
        try:
            response = self.session.get(url, headers=headers, timeout=(10, 30))
        except requests.RequestException:
            self._log(path, 0, self.clock()-start, {})
            raise Deferred('GitHub network failure', self.clock()+30) from None
        self._log(path, response.status_code, self.clock()-start, response.headers)
        status = response.status_code
        if status in (403, 429):
            # A permission denial is not a rate limit; do not retry it indefinitely.
            limited = status == 429 or response.headers.get('X-RateLimit-Remaining') == '0'
            limited = limited or 'rate limit' in response.text.lower() or 'Retry-After' in response.headers
            if not limited:
                raise APIError('GitHub denied access (403)')
            until = self.clock()+max(60, float(response.headers.get('Retry-After', 60)))
            if response.headers.get('X-RateLimit-Remaining') == '0':
                until = max(until, float(response.headers.get('X-RateLimit-Reset', until))+2)
            with self.store.transaction() as db:
                db.execute('INSERT OR REPLACE INTO cache VALUES(?,?,?,?)', ('rate:'+resource, '{}', None, until))
            raise Deferred('GitHub rate limit', until)
        if status == 401:
            raise BudgetReached('GitHub rejected the credential (401); update it before resuming')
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
            # Attribution and dates are sufficient. Do not retain commit-author contact metadata.
            data = [{'author': item.get('author'), 'sha': item.get('sha'), 'html_url': item.get('html_url'),
                     'commit': {'author': {'date': item.get('commit', {}).get('author', {}).get('date')}}}
                    for item in data]
        if persistent_cache:
            with self.store.transaction() as db:
                db.execute('INSERT OR REPLACE INTO cache VALUES(?,?,?,?)',
                           (url, json.dumps(data), response.headers.get('ETag'), self.clock()+ttl))
        else:
            self.memory_cache[url] = {'body': json.dumps(data), 'etag': response.headers.get('ETag'), 'expires_at': self.clock()+ttl}
            while len(self.memory_cache) > 64:
                self.memory_cache.pop(next(iter(self.memory_cache)))
        self.responses_since_prune += 1
        if self.responses_since_prune >= 100:
            self.store.prune_cache()
            self.responses_since_prune = 0
        return data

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
