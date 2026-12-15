"""SQLite state. One file in WAL mode; one connection per process, serialized by a lock, so the
HTTP threads and the scheduler loop never interleave half-finished transactions."""
import sqlite3
import threading

from . import util

SCHEMA = """
CREATE TABLE IF NOT EXISTS run (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, workflow TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
  spec TEXT, vars TEXT, budget TEXT, usage TEXT DEFAULT '{}', affinity TEXT DEFAULT '{}',
  created REAL, started REAL, ended REAL, submitted_by TEXT, cancel_requested INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS task (
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, name TEXT NOT NULL, step TEXT, kind TEXT NOT NULL,
  spec TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, priority INTEGER DEFAULT 0,
  attempts INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 1, not_before REAL DEFAULT 0,
  created REAL, started REAL, ended REAL, exit_code INTEGER, usage TEXT DEFAULT '{}', progress TEXT,
  UNIQUE (run_id, name)
);
CREATE INDEX IF NOT EXISTS task_status ON task(status);
CREATE INDEX IF NOT EXISTS task_run ON task(run_id);
CREATE TABLE IF NOT EXISTS dep (task_id INTEGER, needs_id INTEGER, PRIMARY KEY (task_id, needs_id));
CREATE TABLE IF NOT EXISTS attempt (
  id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, run_id INTEGER NOT NULL, n INTEGER NOT NULL,
  node_id INTEGER, placement INTEGER, payload TEXT, resources TEXT, status TEXT NOT NULL,
  lease_expires REAL, exit_code INTEGER, error TEXT, created REAL, started REAL, ended REAL,
  log_bytes INTEGER DEFAULT 0, usage TEXT DEFAULT '{}', summary TEXT DEFAULT '{}',
  cancel_requested INTEGER DEFAULT 0, pause_requested INTEGER DEFAULT 0, paused INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS attempt_task ON attempt(task_id);
CREATE INDEX IF NOT EXISTS attempt_status ON attempt(status);
CREATE TABLE IF NOT EXISTS node (
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, token_hash TEXT, capabilities TEXT DEFAULT '{}',
  capacity TEXT DEFAULT '{}', status TEXT NOT NULL, last_seen REAL, version TEXT, created REAL,
  draining INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS join_token (
  hash TEXT PRIMARY KEY, label TEXT, created REAL, expires REAL, uses_left INTEGER
);
CREATE TABLE IF NOT EXISTS approval (
  id INTEGER PRIMARY KEY, run_id INTEGER, task_id INTEGER, attempt_id INTEGER, kind TEXT NOT NULL,
  subject TEXT NOT NULL, detail TEXT DEFAULT '{}', status TEXT NOT NULL, requested REAL, decided REAL,
  decided_by TEXT, comment TEXT, ref TEXT
);
CREATE INDEX IF NOT EXISTS approval_status ON approval(status);
CREATE TABLE IF NOT EXISTS artifact (
  id INTEGER PRIMARY KEY, run_id INTEGER, task_id INTEGER, attempt_id INTEGER, name TEXT NOT NULL,
  sha256 TEXT NOT NULL, size INTEGER, kind TEXT, created REAL, meta TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS artifact_task ON artifact(task_id);
CREATE TABLE IF NOT EXISTS event (
  id INTEGER PRIMARY KEY, t REAL NOT NULL, run_id INTEGER, task_id INTEGER, attempt_id INTEGER,
  node_id INTEGER, type TEXT NOT NULL, data TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS event_run ON event(run_id, id);
CREATE TABLE IF NOT EXISTS metric (attempt_id INTEGER, task_id INTEGER, key TEXT, step REAL, value REAL, t REAL);
CREATE INDEX IF NOT EXISTS metric_attempt ON metric(attempt_id, key);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""

JSON_COLS = {"spec", "vars", "budget", "usage", "affinity", "payload", "resources", "capabilities", "capacity",
             "detail", "meta", "data", "progress", "summary"}


class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")
        with self.lock:
            self.conn.executescript(SCHEMA)
        self._depth = 0

    def close(self):
        with self.lock:
            self.conn.close()

    # transactions ---------------------------------------------------------------------------
    def tx(self):
        return _Tx(self)

    # queries --------------------------------------------------------------------------------
    def q(self, sql, args=()):
        with self.lock:
            return [decode(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        with self.lock:
            r = self.conn.execute(sql, args).fetchone()
            return decode(r) if r else None

    def run(self, sql, args=()):
        with self.lock:
            return self.conn.execute(sql, args).lastrowid

    def insert(self, table, **fields):
        fields = {k: (util.dumps(v) if k in JSON_COLS and v is not None and not isinstance(v, str) else v)
                  for k, v in fields.items()}
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        return self.run(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(fields.values()))

    def update(self, table, row_id, **fields):
        if not fields:
            return
        fields = {k: (util.dumps(v) if k in JSON_COLS and v is not None and not isinstance(v, str) else v)
                  for k, v in fields.items()}
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.run(f"UPDATE {table} SET {sets} WHERE id = ?", (*fields.values(), row_id))

    def kv_get(self, key, default=None):
        r = self.one("SELECT value FROM kv WHERE key = ?", (key,))
        return util.loads(r["value"]) if r else default

    def kv_set(self, key, value):
        self.run("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, util.dumps(value)))


class _Tx:
    """BEGIN IMMEDIATE ... COMMIT, re-entrant within one thread."""

    def __init__(self, store):
        self.s = store

    def __enter__(self):
        self.s.lock.acquire()
        if self.s._depth == 0:
            self.s.conn.execute("BEGIN IMMEDIATE")
        self.s._depth += 1
        return self.s

    def __exit__(self, exc, *_):
        self.s._depth -= 1
        try:
            if self.s._depth == 0:
                self.s.conn.execute("ROLLBACK" if exc else "COMMIT")
        finally:
            self.s.lock.release()


def decode(row):
    d = dict(row)
    for k in JSON_COLS & d.keys():
        if isinstance(d[k], str):
            try:
                d[k] = util.loads(d[k])
            except ValueError:
                pass
    return d
