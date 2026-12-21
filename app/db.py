"""SQLite storage: users, sign-in links, sessions, recipes, votes, reports and rate-limit events."""
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT UNIQUE COLLATE NOCASE,
  created REAL NOT NULL, banned INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS login_links (
  hash TEXT PRIMARY KEY, email TEXT NOT NULL, expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions (
  hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS recipes (
  id INTEGER PRIMARY KEY, slug TEXT UNIQUE NOT NULL, user_id INTEGER NOT NULL REFERENCES users(id),
  name TEXT NOT NULL, description TEXT NOT NULL, servings INTEGER NOT NULL, minutes INTEGER,
  ingredients TEXT NOT NULL, steps TEXT NOT NULL, notes TEXT NOT NULL, tags TEXT NOT NULL,
  created REAL NOT NULL, updated REAL NOT NULL,
  hidden INTEGER NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0,
  votes INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS votes (
  user_id INTEGER NOT NULL, recipe_id INTEGER NOT NULL, created REAL NOT NULL,
  PRIMARY KEY (user_id, recipe_id));
CREATE TABLE IF NOT EXISTS reports (
  user_id INTEGER NOT NULL, recipe_id INTEGER NOT NULL, reason TEXT NOT NULL, created REAL NOT NULL,
  PRIMARY KEY (user_id, recipe_id));
CREATE TABLE IF NOT EXISTS api_tokens (
  hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), label TEXT NOT NULL,
  created REAL NOT NULL, last_used REAL);
CREATE TABLE IF NOT EXISTS events (kind TEXT NOT NULL, key TEXT NOT NULL, ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS events_k ON events(kind, key, ts);
CREATE INDEX IF NOT EXISTS recipes_top ON recipes(deleted, hidden, votes DESC, created DESC);
"""


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.execute("PRAGMA foreign_keys=ON")
        self.c.executescript(SCHEMA)
        self.lock = threading.Lock()

    def q(self, sql: str, *args) -> list[sqlite3.Row]:
        with self.lock:
            return self.c.execute(sql, args).fetchall()

    def one(self, sql: str, *args):
        r = self.q(sql, *args)
        return r[0] if r else None

    def run(self, sql: str, *args) -> int:
        with self.lock:
            cur = self.c.execute(sql, args)
            return cur.lastrowid

    def tx(self, stmts: list[tuple]) -> None:
        with self.lock:
            self.c.execute("BEGIN IMMEDIATE")
            try:
                for sql, *args in stmts:
                    self.c.execute(sql, args)
                self.c.execute("COMMIT")
            except Exception:
                self.c.execute("ROLLBACK")
                raise

    def allow(self, kind: str, key: str, limit: int, window: float) -> bool:
        """Rate limit: record an event and say whether it is within `limit` per `window` seconds."""
        now = time.time()
        with self.lock:
            self.c.execute("DELETE FROM events WHERE ts < ?", (now - 86400 * 2,))
            self.c.execute("DELETE FROM login_links WHERE expires < ?", (now - 86400,))
            self.c.execute("DELETE FROM sessions WHERE expires < ?", (now,))
            n = self.c.execute("SELECT COUNT(*) FROM events WHERE kind=? AND key=? AND ts>?",
                               (kind, key, now - window)).fetchone()[0]
            if n >= limit:
                return False
            self.c.execute("INSERT INTO events VALUES (?,?,?)", (kind, key, now))
            return True
