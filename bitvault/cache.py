"""Persistent SQLite cache for HandBrake scan results and media durations."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .hbscan import scan_titles
from .probe import ffprobe_json


def _path_key(path: str | Path) -> str:
    return str(Path(path)).replace("/", "\\").lower()


def media_fingerprint(path: str | Path) -> str:
    """Content fingerprint that works across source and local copies.

    HandBrake scans are expensive (especially over SMB) while a local work copy
    of the same media has a different path/mtime. Hashing the size plus the
    first and last 64 KiB identifies the same media file in both places.
    """
    p = Path(path)
    st = p.stat()
    size = int(st.st_size)
    chunk = 64 * 1024
    digest = hashlib.sha256()
    digest.update(str(size).encode("ascii"))
    with p.open("rb") as fh:
        digest.update(fh.read(chunk))
        if size > chunk:
            start = max(chunk, size - chunk)
            fh.seek(start)
            digest.update(fh.read(chunk))
    return digest.hexdigest()


class MediaCache:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._init()

    def _init(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scan_cache (
                fingerprint TEXT PRIMARY KEY,
                source TEXT,
                size INTEGER,
                mtime_ns INTEGER,
                titles_json TEXT,
                main_feature INTEGER,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS duration_cache (
                path_key TEXT PRIMARY KEY,
                path TEXT,
                size INTEGER,
                mtime_ns INTEGER,
                duration REAL,
                updated_at TEXT
            );
            """
        )
        self.conn.commit()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def get_scan(self, source: str | Path) -> tuple[list[dict], int] | None:
        p = Path(source)
        st = p.stat()
        fp = media_fingerprint(p)
        cur = self.conn.execute(
            "SELECT titles_json, main_feature FROM scan_cache WHERE fingerprint = ?",
            (fp,))
        row = cur.fetchone()
        if row is None:
            return None
        try:
            titles = json.loads(row[0] or "[]")
        except json.JSONDecodeError:
            return None
        return list(titles), int(row[1] or 0)

    def put_scan(self, source: str | Path, titles: list[dict],
                 main_feature: int) -> None:
        p = Path(source)
        st = p.stat()
        fp = media_fingerprint(p)
        self.conn.execute(
            "INSERT OR REPLACE INTO scan_cache"
            "(fingerprint, source, size, mtime_ns, titles_json, main_feature, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (fp, str(p), int(st.st_size), int(st.st_mtime_ns),
             json.dumps(titles, ensure_ascii=False), int(main_feature), self._now()))
        self.conn.commit()

    def get_duration(self, media: str | Path) -> float | None:
        p = Path(media)
        try:
            st = p.stat()
        except OSError:
            return None
        key = _path_key(p)
        cur = self.conn.execute(
            "SELECT size, mtime_ns, duration FROM duration_cache WHERE path_key = ?",
            (key,))
        row = cur.fetchone()
        if row is None:
            return None
        if int(row[0]) != int(st.st_size) or int(row[1]) != int(st.st_mtime_ns):
            return None
        try:
            return float(row[2])
        except (TypeError, ValueError):
            return None

    def put_duration(self, media: str | Path, duration: float) -> None:
        p = Path(media)
        try:
            st = p.stat()
        except OSError:
            return
        self.conn.execute(
            "INSERT OR REPLACE INTO duration_cache"
            "(path_key, path, size, mtime_ns, duration, updated_at) VALUES (?,?,?,?,?,?)",
            (_path_key(p), str(p), int(st.st_size), int(st.st_mtime_ns),
             float(duration), self._now()))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


def scan_titles_cached(cache: MediaCache | None, hb_path: str, source: Path,
                       log_path: Path | None = None,
                       timeout: int | None = 900) -> tuple[list[dict], int]:
    """Return a cached HandBrake scan when the source content is unchanged."""
    if cache is not None:
        try:
            hit = cache.get_scan(source)
        except OSError:
            hit = None
        if hit is not None:
            return hit
    titles, main_feature = scan_titles(hb_path, source, log_path=log_path,
                                       timeout=timeout)
    if cache is not None:
        try:
            cache.put_scan(source, titles, main_feature)
        except OSError:
            pass
    return titles, main_feature


def ffprobe_duration_cached(cache: MediaCache | None, ffprobe_path: str,
                            media: str | Path) -> float:
    """Return duration in seconds, cached by path + size + mtime."""
    if cache is not None:
        cached = cache.get_duration(media)
        if cached is not None:
            return cached
    info = ffprobe_json(ffprobe_path, media)
    duration = float((info.get("format") or {}).get("duration") or 0.0)
    if cache is not None and duration > 0:
        try:
            cache.put_duration(media, duration)
        except OSError:
            pass
    return duration
