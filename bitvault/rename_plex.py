"""Preview and apply metadata-based Plex filename corrections (with manifest)."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from .config import Config
from .metadata import (
    MetadataClient, MetadataError, fetch_episode_info, sanitize_title_for_path,
)
from .series import destination_root, scan_dest_show


def _series_entries(cfg: Config) -> list[dict]:
    rows: list[dict] = []
    for key, scfg in cfg.series.items():
        show_dir = destination_root(cfg, scfg) / scfg.show
        if not show_dir.exists():
            continue
        info = fetch_episode_info(cfg, scfg.show)
        if not info:
            continue
        idx = scan_dest_show(show_dir)
        for f in idx.files:
            ep = info.get((f.season, f.ep_start))
            if not ep:
                continue
            title = sanitize_title_for_path(str(ep.get("title") or "").strip())
            if not title:
                continue
            base = f"{scfg.show} - S{f.season:02d}E{f.ep_start:02d}"
            if f.ep_end > f.ep_start:
                base += f"-E{f.ep_end:02d}"
            new_name = f"{base} - {title}{f.path.suffix}"
            if new_name == f.path.name:
                continue
            new_path = f.path.with_name(new_name)
            if new_path.exists():
                continue
            rows.append({
                "kind": "series_episode", "group": scfg.show,
                "old": str(f.path), "new": str(new_path),
                "note": "episode title from metadata",
            })
    return rows


_MOVIE_FOLDER_RE = re.compile(r"^(.*?)\s*\((\d{4})\)\s*$")


def _movie_entries(cfg: Config) -> list[dict]:
    rows: list[dict] = []
    root = cfg.paths.movies_dest
    if not root.exists():
        return rows
    client = None
    try:
        client = MetadataClient(cfg)
        for folder in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if not folder.is_dir():
                continue
            m = _MOVIE_FOLDER_RE.match(folder.name)
            if not m:
                continue
            title, year_s = m.group(1).strip(), m.group(2)
            year = int(year_s) if year_s.isdigit() else None
            try:
                cands = client.search_movie(title, year)
            except MetadataError:
                continue
            if not cands:
                continue
            best = cands[0]
            if not best.title or not best.year:
                continue
            if best.title.lower() == title.lower() and (year is None or best.year == year):
                continue
            if best.score < 0.82:
                continue
            new_title = sanitize_title_for_path(best.title)
            new_folder_name = f"{new_title} ({best.year})"
            if new_folder_name == folder.name:
                continue
            new_folder = folder.with_name(new_folder_name)
            if new_folder.exists():
                continue
            videos = [p for p in folder.iterdir() if p.is_file()
                      and p.suffix.lower() in (".mkv", ".mp4", ".m4v", ".avi")]
            if not videos:
                continue
            old_file = sorted(videos)[0]
            new_file = new_folder / f"{new_folder_name}{old_file.suffix}"
            rows.append({
                "kind": "movie", "group": new_title,
                "old": str(folder), "new": str(new_folder),
                "old_file": str(old_file), "new_file": str(new_file),
                "note": f"{title} ({year or '?'}) -> {best.title} ({best.year})",
            })
    except Exception:  # noqa: BLE001
        pass
    finally:
        if client is not None:
            client.close()
    return rows


def build_rename_preview(cfg: Config, include_movies: bool = True) -> list[dict]:
    rows = _series_entries(cfg)
    if include_movies:
        rows.extend(_movie_entries(cfg))
    return rows


def apply_rename_entries(cfg: Config, entries: list[dict],
                         log=print) -> Path | None:
    """Apply selected rename entries and write a JSON manifest."""
    if not entries:
        return None
    applied: list[dict] = []
    errors: list[dict] = []
    for entry in entries:
        try:
            if entry.get("kind") == "movie":
                old_folder = Path(entry["old"])
                new_folder = Path(entry["new"])
                old_file = Path(entry["old_file"])
                new_file = Path(entry["new_file"])
                if old_folder != new_folder:
                    old_folder.rename(new_folder)
                cur_file = new_folder / old_file.name
                if cur_file.exists() and cur_file != new_file:
                    cur_file.rename(new_file)
                applied.append(dict(entry))
            else:
                old = Path(entry["old"])
                new = Path(entry["new"])
                old.rename(new)
                applied.append(dict(entry))
            log(f"Renamed: {entry.get('old')} -> {entry.get('new')}")
        except Exception as exc:  # noqa: BLE001
            errors.append({**entry, "error": str(exc)})
            log(f"Rename failed: {entry.get('old')}: {exc}")
    log_dir = cfg.base_dir / "rename_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    manifest = log_dir / f"plex_metadata_fixes_{datetime.now():%Y%m%d_%H%M%S}.json"
    manifest.write_text(json.dumps({
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "applied": applied, "errors": errors,
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest
