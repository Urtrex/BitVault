"""Manual per-disc/per-title mapping overrides stored in a local JSON file."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .config import Config, SeriesConfig
from .series import (
    DestShowIndex, EpisodeTask, make_task_for_episode,
)

OVERRIDES_FILENAME = "mapping_overrides.json"
_ASSIGN_RE = re.compile(r"^[Ss](\d{1,2})[Ee](\d{1,2})(?:\s*-\s*[Ee]?(\d{1,2}))?$")


def overrides_path(cfg: Config) -> Path:
    return cfg.base_dir / OVERRIDES_FILENAME


def load_overrides(cfg: Config) -> dict:
    path = overrides_path(cfg)
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        pass
    return {}


def save_overrides(cfg: Config, data: dict) -> None:
    path = overrides_path(cfg)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def parse_assignment(value: str) -> tuple[int, int, int] | None:
    m = _ASSIGN_RE.match((value or "").strip())
    if not m:
        return None
    season = int(m.group(1))
    ep1 = int(m.group(2))
    ep2 = int(m.group(3)) if m.group(3) else ep1
    if season < 1 or ep1 < 1 or ep2 < ep1:
        return None
    return season, ep1, ep2


def task_override_key(task: EpisodeTask) -> str:
    if task.source_path is not None:
        return task.source_path.name
    return str(int(task.title.get("Index", 0) or 0))


def discard_override(cfg: Config, overrides: dict, show_key: str,
                     disc_label: str, key: str) -> None:
    shows = overrides.setdefault(show_key, {})
    discs = shows.setdefault(disc_label, {})
    discs.pop(key, None)
    if not discs:
        shows.pop(disc_label, None)
    if not shows:
        overrides.pop(show_key, None)
    save_overrides(cfg, overrides)


def apply_overrides(tasks: list[EpisodeTask], disc_label: str, show_key: str,
                    overrides: dict, dest_index: DestShowIndex,
                    backup_show_root: Path, scfg: SeriesConfig,
                    show_dir: Path) -> list[EpisodeTask]:
    """Apply saved manual skip/assignment overrides to a disc's planned tasks."""
    disc_overrides = (overrides.get(show_key) or {}).get(disc_label) or {}
    if not disc_overrides:
        return tasks
    by_key: dict[str, EpisodeTask] = {task_override_key(t): t for t in tasks}
    result: list[EpisodeTask] = []
    handled: set[str] = set()
    for task in tasks:
        key = task_override_key(task)
        if key not in disc_overrides:
            result.append(task)
            continue
        handled.add(key)
        value = str(disc_overrides[key] or "").strip()
        if value.lower() in ("skip", "ignore", "none", ""):
            continue
        spec = parse_assignment(value)
        if spec is None:
            result.append(task)
            continue
        season, ep_start, ep_end = spec
        replacement = make_task_for_episode(
            task.title, task.duration, season, ep_start, ep_end,
            dest_index, backup_show_root, scfg, show_dir)
        result.append(replacement)
    # Overrides for titles that were not planned (e.g. extra titles) cannot be
    # turned into tasks because their scan title metadata is not available yet.
    return result
