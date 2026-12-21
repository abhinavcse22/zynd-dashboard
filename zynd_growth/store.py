"""SQLite source of truth. Task completion and downstream work commit together."""
import json
import sqlite3
from contextlib import contextmanager, closing
from pathlib import Path
from .config import utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
 id INTEGER PRIMARY KEY, state TEXT NOT NULL DEFAULT 'queued', config TEXT NOT NULL,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, heartbeat TEXT,
 worker_owner TEXT, lease_until REAL DEFAULT 0, active_seconds REAL DEFAULT 0,
 request_count INTEGER DEFAULT 0, cache_hits INTEGER DEFAULT 0,
 duplicate_count INTEGER DEFAULT 0, candidate_attempts INTEGER DEFAULT 0,
 last_error TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS developers (
 github_id INTEGER PRIMARY KEY, username TEXT NOT NULL COLLATE NOCASE UNIQUE,
 profile TEXT, discovered_at TEXT NOT NULL, enriched_at TEXT);
CREATE TABLE IF NOT EXISTS aliases (
 username TEXT PRIMARY KEY COLLATE NOCASE, github_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS run_developers (
 run_id INTEGER NOT NULL, github_id INTEGER NOT NULL,
 score INTEGER DEFAULT 0, priority TEXT DEFAULT 'Unqualified',
 assessment TEXT DEFAULT '{}', PRIMARY KEY(run_id, github_id));
CREATE TABLE IF NOT EXISTS repositories (
 github_id INTEGER PRIMARY KEY, full_name TEXT NOT NULL, data TEXT NOT NULL,
 readme TEXT DEFAULT '', fetched_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS evidence (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, github_id INTEGER NOT NULL,
 repo_id INTEGER NOT NULL, relationship TEXT NOT NULL, category TEXT NOT NULL,
 source_url TEXT NOT NULL, activity_at TEXT, details TEXT NOT NULL,
 UNIQUE(run_id,github_id,repo_id,relationship,category,source_url));
CREATE TABLE IF NOT EXISTS contacts (
 github_id INTEGER NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL,
 source_url TEXT NOT NULL, preferences TEXT NOT NULL DEFAULT 'unknown',
 observed_at TEXT NOT NULL, PRIMARY KEY(github_id,kind,value,source_url));
CREATE TABLE IF NOT EXISTS tasks (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, kind TEXT NOT NULL,
 task_key TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
 attempts INTEGER DEFAULT 0, available_at REAL DEFAULT 0, error TEXT DEFAULT '',
 UNIQUE(run_id,kind,task_key));
CREATE INDEX IF NOT EXISTS task_queue ON tasks(run_id,state,available_at,id);
CREATE TABLE IF NOT EXISTS query_progress (
 run_id INTEGER NOT NULL, root TEXT NOT NULL, repository_count INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(run_id,root));
CREATE INDEX IF NOT EXISTS developer_evidence ON evidence(run_id,github_id);
CREATE INDEX IF NOT EXISTS evidence_github_run ON evidence(github_id,run_id);
CREATE INDEX IF NOT EXISTS run_developers_run_score ON run_developers(run_id,score);
CREATE INDEX IF NOT EXISTS contacts_github_kind ON contacts(github_id,kind);
CREATE TABLE IF NOT EXISTS cache (
 url TEXT PRIMARY KEY, body TEXT NOT NULL, etag TEXT, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS api_log (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, path TEXT NOT NULL,
 status INTEGER NOT NULL, elapsed REAL NOT NULL, observed_at TEXT NOT NULL,
 remaining INTEGER, reset_at TEXT);
CREATE TABLE IF NOT EXISTS tracking (
 github_id INTEGER NOT NULL, campaign_id TEXT NOT NULL,
 registration TEXT NOT NULL DEFAULT 'unknown', newsletter TEXT NOT NULL DEFAULT 'unknown',
 PRIMARY KEY(github_id,campaign_id));
CREATE TABLE IF NOT EXISTS consent_events (
 id INTEGER PRIMARY KEY, github_id INTEGER NOT NULL, campaign_id TEXT NOT NULL,
 scope TEXT NOT NULL, state TEXT NOT NULL, source_url TEXT NOT NULL,
 wording TEXT NOT NULL, observed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS suppressions (
 identifier TEXT PRIMARY KEY COLLATE NOCASE, reason TEXT NOT NULL, observed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS legacy_identities (
 username TEXT NOT NULL COLLATE NOCASE, source TEXT NOT NULL,
 PRIMARY KEY(username,source));
PRAGMA user_version=1;
"""


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def strip_nul(value):
    """Strip NUL (0x00) bytes from text parameters so PostgreSQL text columns never reject them."""
    return value.replace('\x00', '') if isinstance(value, str) else value


def _sanitize_args(args):
    if isinstance(args, dict):
        return {k: strip_nul(v) for k, v in args.items()}
    if isinstance(args, (list, tuple)):
        return tuple(strip_nul(v) for v in args)
    return args


class Store:
    backend = 'sqlite'
    def __init__(self, path):
        self.worker_identity = None
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=30, factory=ClosingConnection)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=30000')
        return db

    @contextmanager
    def transaction(self):
        db = self.connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            if self.worker_identity:
                from .postgres_store import LeaseLost
                import time
                run_id, owner = self.worker_identity
                row = db.execute('SELECT worker_owner,lease_until FROM runs WHERE id=?', (run_id,)).fetchone()
                if not row or row['worker_owner'] != owner or row['lease_until'] <= time.time():
                    raise LeaseLost('Worker lease was reclaimed; stale writes were rejected.')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def rows(self, sql, args=()):
        with self.connect() as db:
            return [dict(r) for r in db.execute(sql, args)]

    def run(self, run_id):
        rows = self.rows('SELECT * FROM runs WHERE id=?', (run_id,))
        if not rows:
            raise ValueError('Unknown run')
        return rows[0]

    def create_run(self, config, queries):
        with self.transaction() as db:
            now = utcnow()
            run_id = db.execute('INSERT INTO runs(config,created_at,updated_at) VALUES(?,?,?)',
                                (json.dumps(config), now, now)).lastrowid
            for i, query in enumerate(queries):
                kind = query.get('kind', 'search')
                if kind == 'repository':
                    full_name = query['repo_full_name']
                    key = f"seed:{full_name.lower()}"
                    payload = {
                        'repo_full_name': full_name,
                        'category': query.get('category', 'agents'),
                        'root': query.get('root', key),
                        'query': query.get('query', key),
                    }
                    self.enqueue(db, run_id, 'repository', key, payload)
                else:
                    self.enqueue(db, run_id, kind, str(i), {**query, 'page': 1, 'root': str(i)})
            return run_id

    @staticmethod
    def enqueue(db, run_id, kind, key, payload):
        db.execute('INSERT OR IGNORE INTO tasks(run_id,kind,task_key,payload) VALUES(?,?,?,?)',
                   (run_id, kind, key, json.dumps(payload)))

    def set_state(self, run_id, state):
        if state not in ('paused', 'queued', 'cancelled'):
            raise ValueError('Unsupported control')
        with self.transaction() as db:
            # The worker releases its lease after observing the requested state.
            db.execute('UPDATE runs SET state=?,updated_at=? WHERE id=?', (state, utcnow(), run_id))

    def update_run_limits(self, run_id, *, target_profiles, max_candidates, max_requests):
        """Raise bounds without starting/requeueing a run or changing its records."""
        import time
        limits = {'target_profiles': (target_profiles, 150000),
                  'max_candidates': (max_candidates, 250000),
                  'max_requests': (max_requests, 600000)}
        with self.transaction() as db:
            run = db.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
            if not run or run['state'] not in ('paused', 'pilot_complete', 'completed', 'completed_with_errors'):
                raise ValueError('Pause the run and wait for its worker to stop before editing limits.')
            if run['worker_owner'] and run['lease_until'] > time.time():
                raise ValueError('The worker has not released its lease yet; wait before editing limits.')
            config = json.loads(run['config'])
            for key, (value, ceiling) in limits.items():
                old = config[key]
                if type(value) is not int or value < old or value > max(old, ceiling):
                    raise ValueError(f'{key} can only be raised, up to {max(old, ceiling):,}.')
            if max_candidates < target_profiles:
                raise ValueError('Candidate limit must be at least the profile target.')
            config.update({key: value for key, (value, _) in limits.items()})
            db.execute('UPDATE runs SET config=?,updated_at=? WHERE id=?',
                       (json.dumps(config), utcnow(), run_id))
        return config

    @staticmethod
    def repository_at_capacity(db, run_id, repo_id, limit):
        return db.execute('SELECT count(DISTINCT github_id) FROM evidence WHERE run_id=? AND repo_id=?',
                          (run_id, repo_id)).fetchone()[0] >= limit

    def add_candidate(self, db, run_id, user, repo, relationship, category,
                      source_url, activity_at=None, details=None):
        if not user or user.get('type') not in (None, 'User') or '[bot]' in user.get('login', '').lower():
            return False
        uid = user.get('id')
        if not uid or not user.get('login'):
            return False
        config = json.loads(db.execute('SELECT config FROM runs WHERE id=?', (run_id,)).fetchone()[0])
        linked = db.execute('SELECT 1 FROM evidence WHERE run_id=? AND repo_id=? AND github_id=? LIMIT 1',
                            (run_id, repo['id'], uid)).fetchone()
        if not linked and self.repository_at_capacity(db, run_id, repo['id'],
                                                      config.get('max_candidates_per_repo', 25)):
            return False
        known = db.execute('SELECT 1 FROM run_developers WHERE run_id=? AND github_id=?', (run_id, uid)).fetchone()
        count = db.execute('SELECT count(*) FROM run_developers WHERE run_id=?', (run_id,)).fetchone()[0]
        if not known and count >= config['max_candidates']:
            return False
        db.execute('UPDATE runs SET candidate_attempts=candidate_attempts+1,duplicate_count=duplicate_count+? WHERE id=?',
                   (int(bool(known)), run_id))
        db.execute('INSERT INTO developers(github_id,username,discovered_at) VALUES(?,?,?) '
                   'ON CONFLICT(github_id) DO UPDATE SET username=excluded.username', (uid, user['login'], utcnow()))
        db.execute('INSERT OR REPLACE INTO aliases VALUES(?,?)', (user['login'], uid))
        db.execute('INSERT OR IGNORE INTO run_developers(run_id,github_id) VALUES(?,?)', (run_id, uid))
        db.execute('INSERT OR IGNORE INTO evidence(run_id,github_id,repo_id,relationship,category,source_url,activity_at,details) '
                   'VALUES(?,?,?,?,?,?,?,?)', (run_id, uid, repo['id'], relationship, category,
                                             source_url, activity_at, json.dumps(details or {})))
        # New evidence can change an existing score. Re-open its one profile task.
        self.enqueue(db, run_id, 'profile', str(uid), {'id': uid, 'login': user['login']})
        db.execute("""UPDATE tasks SET payload=?,
                   attempts=CASE WHEN state='done' THEN 0 ELSE attempts END,
                   available_at=CASE WHEN state='done' THEN 0 ELSE available_at END,
                   error=CASE WHEN state='done' THEN '' ELSE error END,
                   state=CASE WHEN state='done' THEN 'pending' ELSE state END
                   WHERE run_id=? AND kind='profile' AND task_key=?""",
                   (json.dumps({'id': uid, 'login': user['login']}), run_id, str(uid)))
        return not known

    @staticmethod
    def _list_master_developers(db, min_score=0):
        """Fetch deduplicated master developer rows on an already-open DB connection."""
        rows = [dict(r) for r in db.execute('''SELECT d.github_id, d.username, d.profile, d.discovered_at, d.enriched_at,
            rd.run_id, rd.score, rd.priority, rd.assessment, r.config AS run_config,
            rs.runs_seen
            FROM run_developers rd
            JOIN developers d USING(github_id)
            JOIN runs r ON r.id=rd.run_id
            JOIN (SELECT github_id, COUNT(DISTINCT run_id) AS runs_seen FROM run_developers GROUP BY github_id) rs USING(github_id)
            WHERE rd.score>=?''', (min_score,))]
        best = {}
        config_cache = {}
        for row in rows:
            uid = row['github_id']
            rank = (
                int(row['score'] or 0),
                1 if (row['assessment'] and row['assessment'] != '{}') else 0,
                row['enriched_at'] or '',
                int(row['run_id'] or 0),
            )
            current = best.get(uid)
            if current is None or rank > current[0]:
                raw_cfg = row.get('run_config') or '{}'
                if raw_cfg not in config_cache:
                    config_cache[raw_cfg] = json.loads(raw_cfg)
                item = {k: v for k, v in row.items() if k != 'run_config'}
                item['prioritize_india'] = config_cache[raw_cfg].get('prioritize_india', True)
                item['runs_seen'] = int(row.get('runs_seen') or 1)
                best[uid] = (rank, item)
        return sorted((item for _, item in best.values()), key=lambda r: (-int(r['score'] or 0), r['username'].casefold()))

    def list_master_developers(self, min_score=0):
        """Deduplicated master list of developers across ALL runs (highest score, most recently enriched)."""
        with self.connect() as db:
            return self._list_master_developers(db, min_score=min_score)

    def master_stats(self):
        """Aggregate deduplicated metrics across ALL runs using pure SQL (no JSON blob downloads)."""
        from collections import Counter
        with self.connect() as db:
            runs = [dict(r) for r in db.execute(
                'SELECT state, request_count, cache_hits, active_seconds, duplicate_count, candidate_attempts FROM runs')]
            agg = dict(db.execute('''WITH best AS (
                SELECT rd.github_id,
                       MAX(rd.score) AS max_score,
                       MAX(CASE WHEN rd.assessment!='{}' THEN 1 ELSE 0 END) AS is_enriched
                FROM run_developers rd
                GROUP BY rd.github_id
            ),
            email_users AS (
                SELECT DISTINCT github_id FROM contacts WHERE kind='email' AND trim(value)!=''
            )
            SELECT COUNT(*) AS candidates,
                   COALESCE(SUM(best.is_enriched), 0) AS enriched,
                   COALESCE(SUM(CASE WHEN best.is_enriched=1 AND best.max_score>=25 THEN 1 ELSE 0 END), 0) AS qualified,
                   COALESCE(SUM(CASE WHEN best.is_enriched=1 AND eu.github_id IS NOT NULL THEN 1 ELSE 0 END), 0) AS email_profiles,
                   COALESCE(SUM(CASE WHEN best.is_enriched=1 AND best.max_score>=25 AND eu.github_id IS NOT NULL THEN 1 ELSE 0 END), 0) AS qualified_with_email
            FROM best
            LEFT JOIN email_users eu USING(github_id)''').fetchone())
        return {
            'total_runs': len(runs),
            'run_states': dict(Counter(r['state'] for r in runs)),
            'candidates': int(agg['candidates'] or 0),
            'enriched': int(agg['enriched'] or 0),
            'qualified': int(agg['qualified'] or 0),
            'email_profiles': int(agg['email_profiles'] or 0),
            'qualified_with_email': int(agg['qualified_with_email'] or 0),
            'request_count': sum(int(r['request_count'] or 0) for r in runs),
            'cache_hits': sum(int(r['cache_hits'] or 0) for r in runs),
            'active_seconds': sum(float(r['active_seconds'] or 0) for r in runs),
            'duplicate_count': sum(int(r['duplicate_count'] or 0) for r in runs),
            'candidate_attempts': sum(int(r['candidate_attempts'] or 0) for r in runs),
        }

    def stats(self, run_id):
        with self.connect() as db:
            run_row = db.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
            if not run_row:
                raise ValueError('Unknown run')
            run = dict(run_row)
            totals = dict(db.execute('''SELECT count(*) candidates,
              sum(CASE WHEN rd.assessment!='{}' THEN 1 ELSE 0 END) enriched,
              sum(CASE WHEN rd.score>=25 THEN 1 ELSE 0 END) qualified
              FROM run_developers rd JOIN developers d USING(github_id) WHERE run_id=?''', (run_id,)).fetchone())
            tasks = {r['state']: r['n'] for r in db.execute('SELECT state,count(*) n FROM tasks WHERE run_id=? GROUP BY state', (run_id,))}
        return {**run, **{k: v or 0 for k, v in totals.items()}, 'tasks': tasks}

    def backup(self, destination):
        with self.connect() as source, closing(sqlite3.connect(destination)) as target:
            source.backup(target)

    def prune_cache(self, max_bytes=256*1024*1024):
        """Evict only disposable response bodies; preserve identities/evidence/cooldowns."""
        import time
        removed = 0
        with self.transaction() as db:
            removed += db.execute("DELETE FROM cache WHERE url NOT LIKE 'rate:%' AND expires_at<?", (time.time(),)).rowcount
            entries = db.execute("SELECT url,length(body) size FROM cache WHERE url NOT LIKE 'rate:%' ORDER BY expires_at", ()).fetchall()
            total = sum(r['size'] for r in entries)
            for row in entries:
                if total <= max_bytes:
                    break
                db.execute('DELETE FROM cache WHERE url=?', (row['url'],))
                total -= row['size']
                removed += 1
        return removed
