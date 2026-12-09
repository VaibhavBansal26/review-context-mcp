"""SQLite persistence for the repo index, reviews and findings."""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS files (
  path TEXT PRIMARY KEY, module TEXT NOT NULL, dotted TEXT NOT NULL, sha TEXT NOT NULL,
  is_test INTEGER NOT NULL, error TEXT, exports TEXT
);
CREATE TABLE IF NOT EXISTS symbols (
  id INTEGER PRIMARY KEY, qualname TEXT NOT NULL, file TEXT NOT NULL, kind TEXT NOT NULL,
  line INTEGER, end_line INTEGER, public INTEGER, signature TEXT, decorators TEXT
);
CREATE INDEX IF NOT EXISTS ix_sym_q ON symbols(qualname);
CREATE INDEX IF NOT EXISTS ix_sym_f ON symbols(file);
CREATE TABLE IF NOT EXISTS refs (
  id INTEGER PRIMARY KEY, src_file TEXT NOT NULL, target TEXT NOT NULL, kind TEXT NOT NULL, line INTEGER
);
CREATE INDEX IF NOT EXISTS ix_ref_t ON refs(target);
CREATE INDEX IF NOT EXISTS ix_ref_f ON refs(src_file);
CREATE TABLE IF NOT EXISTS idents (file TEXT NOT NULL, name TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_id_n ON idents(name);
CREATE INDEX IF NOT EXISTS ix_id_f ON idents(file);
CREATE TABLE IF NOT EXISTS reviews (
  review_id TEXT PRIMARY KEY, base TEXT, head TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, data TEXT
);
CREATE TABLE IF NOT EXISTS findings (
  fingerprint TEXT PRIMARY KEY, review_id TEXT NOT NULL, file TEXT, line_start INTEGER, line_end INTEGER,
  category TEXT, severity TEXT, requested_severity TEXT, message TEXT, quote TEXT, claim TEXT,
  evidence TEXT, status TEXT NOT NULL, downgraded_reason TEXT, dismiss_reason TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
"""


def store_path(repo: Path) -> Path:
    home = Path(os.environ.get("REVIEW_CONTEXT_HOME") or Path.home() / ".review-context-mcp")
    return home / (hashlib.sha1(str(repo).encode()).hexdigest()[:16] + ".sqlite")


class Store:
    def __init__(self, repo: Path):
        path = store_path(repo)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    def get_meta(self, key: str) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def delete_file(self, path: str) -> None:
        for t, col in (("symbols", "file"), ("refs", "src_file"), ("idents", "file"), ("files", "path")):
            self.db.execute(f"DELETE FROM {t} WHERE {col}=?", (path,))
