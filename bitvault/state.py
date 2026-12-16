"""SQLite state store for safe resume and audit logging."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path


class StateStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._init()

    def _init(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS completed (
                key TEXT PRIMARY KEY,
                source TEXT,
                title_index INTEGER,
                target TEXT,
                size INTEGER,
                duration REAL,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS failures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT,
                title_index INTEGER,
                target TEXT,
                error TEXT,
                created_at TEXT
            );
            """
        )
        self.conn.commit()

    @staticmethod
    def key_for(target: str | Path) -> str:
        return str(target).replace("/", "\\").lower()

    def is_done(self, target: str | Path) -> bool:
        cur = self.conn.execute("SELECT 1 FROM completed WHERE key = ?",
                                (self.key_for(target),))
        return cur.fetchone() is not None

    def mark_done(self, source: str | Path, title_index: int,
                  target: str | Path, size: int, duration: float) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.conn.execute(
            "INSERT OR REPLACE INTO completed(key, source, title_index, target, size, duration, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (self.key_for(target), str(source), int(title_index), str(target),
             int(size), float(duration), now),
        )
        self.conn.commit()

    def record_failure(self, source: str | Path, title_index: int,
                       target: str | Path, error: str) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.conn.execute(
            "INSERT INTO failures(source, title_index, target, error, created_at) VALUES (?,?,?,?,?)",
            (str(source), int(title_index), str(target), error[:4000], now),
        )
        self.conn.commit()

    def list_failures(self, limit: int = 200) -> list[dict]:
        cur = self.conn.execute(
            "SELECT id, source, title_index, target, error, created_at "
            "FROM failures ORDER BY id DESC LIMIT ?", (int(limit),))
        rows = cur.fetchall()
        return [
            {"id": r[0], "source": r[1], "title_index": r[2], "target": r[3],
             "error": r[4], "created_at": r[5]}
            for r in rows
        ]

    def clear_failures(self) -> None:
        self.conn.execute("DELETE FROM failures")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
