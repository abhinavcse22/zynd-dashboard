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
                self.enqueue(db, run_id, 'search', str(i), {**query, 'page': 1, 'root': str(i)})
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

    def add_candidate(self, db, run_id, user, repo, relationship, category,
                      source_url, activity_at=None, details=None):
        if not user or user.get('type') not in (None, 'User') or '[bot]' in user.get('login', '').lower():
            return False
        uid = user.get('id')
        if not uid or not user.get('login'):
            return False
        config = json.loads(db.execute('SELECT config FROM runs WHERE id=?', (run_id,)).fetchone()[0])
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
        db.execute("UPDATE tasks SET state='pending' WHERE run_id=? AND kind='profile' AND task_key=? AND state='done'",
                   (run_id, str(uid)))
        return not known

    def stats(self, run_id):
        run = self.run(run_id)
        with self.connect() as db:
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
