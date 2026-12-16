"""Startup cleanup of stale temporary work folders and expired backups."""

from __future__ import annotations

import time
from pathlib import Path

from .config import Config
from .transfer import permanent_delete


def cleanup_stale_work(cfg: Config, log=print) -> int:
    root = cfg.paths.work_dir / "work"
    if not root.exists():
        return 0
    freed = permanent_delete(root)
    if freed:
        log(f"Startup cleanup: removed stale temporary work files "
            f"({freed / (1024 * 1024):.1f} MB).")
    return freed


def cleanup_old_backups(cfg: Config, log=print) -> int:
    hours = float(cfg.encoding.keep_backups_hours)
    if hours <= 0:
        return 0
    root = cfg.paths.backup_dir
    if not root.exists():
        return 0
    cutoff = time.time() - hours * 3600.0
    removed = 0
    for p in sorted(root.rglob("*"), key=lambda x: len(x.parts), reverse=True):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                removed += permanent_delete(p)
        except OSError:
            pass
    for p in sorted(root.rglob("*"), key=lambda x: len(x.parts), reverse=True):
        if p.is_dir():
            try:
                if not any(p.iterdir()):
                    p.rmdir()
            except OSError:
                pass
    if removed:
        log(f"Startup cleanup: removed expired backups "
            f"({removed / (1024 * 1024):.1f} MB).")
    return removed


def startup_cleanup(cfg: Config, log=print) -> None:
    cleanup_stale_work(cfg, log=log)
    cleanup_old_backups(cfg, log=log)
