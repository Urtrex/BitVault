"""Detect new source shows, propose config values and append them to config.toml."""

from __future__ import annotations

import difflib
import json
import math
import os
import re
import statistics
import tomllib
import unicodedata
from pathlib import Path

from .analyzer import duration_seconds, is_commentary_title
from .cache import MediaCache, ffprobe_duration_cached, scan_titles_cached
from .config import Config
from .metadata import MetadataClient, query_from_name
from .series import (
    AUTO_MEDIA_EXTS, DISC_RE, DISC_NUM_RE, PART_RE, SEASON_RE, SOURCE_EXTS,
    scan_dest_show,
)

SKIP_DIRS = {
    "BDMV", "CERTIFICATE", "MAKEMKV", "AACS", "STREAM", "CLIPINF", "PLAYLIST",
    "AUXDATA", "BACKUP", "JAR", "META", "BDJO", "#recycle", "@eaDir", ".git",
    "$RECYCLE.BIN", "Plex Versions",
}


def _norm_name(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"\([^)]*\)", " ", text)
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _match_existing_plex(cfg: Config, source_folder: str) -> str | None:
    try:
        if not cfg.paths.series_dest.exists():
            return None
        names = [p.name for p in cfg.paths.series_dest.iterdir() if p.is_dir()]
    except OSError:
        return None
    target = _norm_name(source_folder)
    best: tuple[float, str] | None = None
    for name in names:
        norm = _norm_name(name)
        if not norm:
            continue
        ratio = 1.0 if norm == target else difflib.SequenceMatcher(None, target, norm).ratio()
        if target in norm or norm in target:
            ratio = max(ratio, 0.9)
        if best is None or ratio > best[0]:
            best = (ratio, name)
    if best and best[0] >= 0.82:
        return best[1]
    return None


def _collect_top(top: Path) -> tuple[list[Path], list[Path], list[Path]]:
    """Bounded scan of one top folder (disc/season dirs one or two levels deep)."""
    media: list[Path] = []
    range_dirs: list[Path] = []
    season_dirs: list[Path] = []

    def add_media(folder: Path) -> None:
        try:
            for p in folder.iterdir():
                if p.is_file() and p.suffix.lower() in AUTO_MEDIA_EXTS:
                    media.append(p)
        except OSError:
            pass

    try:
        entries = list(top.iterdir())
    except OSError:
        return media, range_dirs, season_dirs
    add_media(top)
    for entry in entries:
        if not entry.is_dir() or entry.name in SKIP_DIRS or entry.name.startswith((".", "#")):
            continue
        name = entry.name
        if DISC_RE.search(name):
            range_dirs.append(entry)
            add_media(entry)
            continue
        if SEASON_RE.search(name) or PART_RE.search(name) or DISC_NUM_RE.search(name):
            season_dirs.append(entry)
            try:
                children = list(entry.iterdir())
            except OSError:
                continue
            for child in children:
                if not child.is_dir() or child.name in SKIP_DIRS or child.name.startswith((".", "#")):
                    continue
                if DISC_RE.search(child.name):
                    range_dirs.append(child)
                    add_media(child)
                elif DISC_NUM_RE.search(child.name):
                    season_dirs.append(child)
                    add_media(child)
            add_media(entry)
    return media, range_dirs, season_dirs


def discover_source_shows(cfg: Config) -> list[dict]:
    """Find source folders that look like TV shows and are not configured yet."""
    root = cfg.paths.source_root
    if not root.exists():
        raise FileNotFoundError(f"Source root not found: {root}")
    known = {k.lower() for k in cfg.series.keys()}
    ignore = {x.lower() for x in cfg.ignore_source_folders}
    results: list[dict] = []
    for top in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not top.is_dir() or top.name.startswith((".", "#")):
            continue
        if top.name.lower() in known or top.name.lower() in ignore:
            continue
        media, range_dirs, season_dirs = _collect_top(top)
        if not media:
            continue
        is_tv_like = bool(range_dirs or season_dirs) or len(media) >= 2
        if not is_tv_like:
            continue
        iso_only = all(p.suffix.lower() in (".iso", ".m2ts") for p in media)
        if range_dirs:
            # Count media per range disc folder.
            per_disc = {d: 0 for d in range_dirs}
            for p in media:
                for d in range_dirs:
                    try:
                        p.relative_to(d)
                    except ValueError:
                        continue
                    per_disc[d] += 1
                    break
            mostly_single = sum(1 for n in per_disc.values() if n == 1) >= max(1, len(per_disc) // 2)
            quick_strategy = ("disc_cumulative" if iso_only and mostly_single
                              else "files_cumulative")
        else:
            quick_strategy = "disc_auto"
        existing = _match_existing_plex(cfg, top.name)
        max_end = 0
        for d in range_dirs:
            m = DISC_RE.search(d.name)
            if m:
                max_end = max(max_end, int(m.group(3)))
        results.append({
            "source_folder": top.name,
            "display": str(top.relative_to(root)),
            "quick_strategy": quick_strategy,
            "media_count": len(media),
            "range_count": len(range_dirs),
            "season_count": len(season_dirs),
            "max_episode": max_end,
            "existing_show": existing,
        })
    return results


def _clean_show_name(source_folder: str) -> str:
    text = re.sub(r"\(\s*(?:series|serie|complete)\s*\)", "", source_folder, flags=re.I)
    return re.sub(r"\s+", " ", text).strip(" -_") or source_folder


def propose_series_config(cfg: Config, source_folder: str, hb: str,
                          ffprobe: str, cache: MediaCache | None = None) -> dict:
    """Build a proposal for config.toml based on source layout, Plex and scan data."""
    own_cache = cache is None
    if own_cache:
        cache = MediaCache(cfg.paths.cache_db)
    try:
        return _propose(cfg, source_folder, hb, ffprobe, cache)
    finally:
        if own_cache and cache is not None:
            cache.close()


def _propose(cfg: Config, source_folder: str, hb: str, ffprobe: str,
             cache: MediaCache) -> dict:
    root = cfg.paths.source_root / source_folder
    if not root.exists():
        raise FileNotFoundError(f"Source folder not found: {root}")
    media, range_dirs, season_dirs = _collect_top(root)
    if not media:
        raise ValueError(f"No media files found in {root}")
    iso_only = all(p.suffix.lower() in (".iso", ".m2ts") for p in media)
    max_end = 0
    for d in range_dirs:
        m = DISC_RE.search(d.name)
        if m:
            max_end = max(max_end, int(m.group(3)))
    existing_show = _match_existing_plex(cfg, source_folder)
    existing_index = None
    if existing_show:
        existing_index = scan_dest_show(cfg.paths.series_dest / existing_show)
    if range_dirs:
        per_disc = {d: [] for d in range_dirs}
        for p in media:
            for d in range_dirs:
                try:
                    p.relative_to(d)
                except ValueError:
                    continue
                per_disc[d].append(p)
                break
        mostly_single = sum(1 for v in per_disc.values() if len(v) == 1) >= max(1, len(per_disc) // 2)
        strategy = "disc_cumulative" if iso_only and mostly_single else "files_cumulative"
    else:
        strategy = "disc_auto" if existing_show else "files_cumulative"
    if strategy == "disc_auto" and not existing_show:
        strategy = "files_cumulative"

    # Estimate episode durations from the first disc/media files.
    durations: list[float] = []
    surround_any = False
    stereo_any = False
    scan_note = ""
    try:
        first_media: list[Path]
        if strategy == "files_cumulative" and range_dirs:
            first_disc = sorted(range_dirs, key=lambda p: p.name.lower())[0]
            first_media = sorted(
                [p for p in media if first_disc in p.parents],
                key=lambda p: p.name.lower())[:4]
        else:
            first_media = sorted(media, key=lambda p: str(p).lower())[:1]
        if strategy == "files_cumulative":
            for p in first_media[:3]:
                try:
                    d = ffprobe_duration_cached(cache, ffprobe, p)
                    if 5 * 60 <= d <= 240 * 60:
                        durations.append(d)
                except Exception:  # noqa: BLE001
                    pass
        else:
            for p in first_media[:1]:
                try:
                    titles, _ = scan_titles_cached(cache, hb, p, log_path=None)
                except Exception:  # noqa: BLE001
                    titles = []
                for t in titles:
                    if not (t.get("AudioList") or []):
                        continue
                    if is_commentary_title(t):
                        continue
                    d = duration_seconds(t)
                    if not (5 * 60 <= d <= 240 * 60):
                        continue
                    durations.append(d)
                    auds = t.get("AudioList") or []
                    if any(int(a.get("ChannelCount") or 0) > 2 for a in auds):
                        surround_any = True
                    if any(int(a.get("ChannelCount") or 0) <= 2 for a in auds):
                        stereo_any = True
    except Exception as exc:  # noqa: BLE001
        scan_note = f"Could not analyze durations ({exc}); using defaults."

    if durations:
        min_m = min(durations) / 60.0
        max_m = max(durations) / 60.0
        med_m = statistics.median(durations) / 60.0
        min_ep = max(5, int((min_m * 0.9) // 5 * 5))
        max_ep = max(min_ep + 5, int(math.ceil((max_m * 1.1) / 5.0) * 5))
        typical = round(med_m, 1) if strategy == "disc_auto" else 0.0
    else:
        min_ep, max_ep, typical = 15.0, 65.0, 0.0
    show = existing_show or _clean_show_name(source_folder)
    if not existing_show:
        try:
            client = MetadataClient(cfg)
            try:
                q, year = query_from_name(source_folder)
                cands = client.search_tv(q, year)
                if cands and cands[0].score >= 0.5:
                    show = cands[0].display_name
            finally:
                client.close()
        except Exception:  # noqa: BLE001
            pass
    season_lengths: list[int] = []
    if strategy in ("files_cumulative", "disc_cumulative") and not existing_show and max_end > 0:
        season_lengths = [max_end]
    skip_labels = ["Bonus"] if any(
        "bonus" in str(p).lower() for p in range_dirs + media) else []
    notes = [
        f"Layout: {len(media)} media file(s), {len(range_dirs)} range disc folder(s), "
        f"{len(season_dirs)} season/disc folder(s).",
    ]
    if existing_show:
        n_eps = len(existing_index.files) if existing_index else 0
        notes.append(f"Existing Plex show matched: {existing_show} ({n_eps} episode file(s)).")
    else:
        notes.append("No existing Plex show matched; this will create a new show folder.")
    if scan_note:
        notes.append(scan_note)
    if durations:
        notes.append(f"Proposed ranges based on {len(durations)} sampled title(s).")
    notes.append("Enable match_by_duration when the show has irregular/bonus discs; "
                 "prefer manual check in Mapping preview.")
    return {
        "source_folder": source_folder,
        "show": show,
        "strategy": strategy,
        "min_episode_minutes": float(min_ep),
        "max_episode_minutes": float(max_ep),
        "typical_episode_minutes": float(typical),
        "use_disc_label_counts": False,
        "match_by_duration": False,
        "metadata_mapping": True,
        "skip_disc_labels": skip_labels,
        "season_lengths": season_lengths,
        "backup_existing": bool(existing_show),
        "prefer_surround_audio": bool(surround_any and stereo_any),
        "notes": notes,
    }


def _toml_string(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def format_series_table(source_folder: str, proposal: dict) -> str:
    key = _toml_string(source_folder)
    lines = [f"[series.{key}]"]
    lines.append(f"show = {_toml_string(proposal.get('show') or source_folder)}")
    lines.append(f"strategy = {_toml_string(proposal.get('strategy') or 'files_cumulative')}")
    lines.append(f"min_episode_minutes = {float(proposal.get('min_episode_minutes', 15)):g}")
    lines.append(f"max_episode_minutes = {float(proposal.get('max_episode_minutes', 65)):g}")
    if float(proposal.get("typical_episode_minutes", 0) or 0) > 0:
        lines.append(f"typical_episode_minutes = "
                     f"{float(proposal['typical_episode_minutes']):g}")
    if proposal.get("use_disc_label_counts"):
        lines.append("use_disc_label_counts = true")
    if proposal.get("match_by_duration"):
        lines.append("match_by_duration = true")
    if not proposal.get("metadata_mapping", True):
        lines.append("metadata_mapping = false")
    labels = [str(x) for x in proposal.get("skip_disc_labels", [])]
    lines.append("skip_disc_labels = " + json.dumps(labels, ensure_ascii=False))
    if proposal.get("season_lengths"):
        lengths = [int(x) for x in proposal["season_lengths"]]
        lines.append("season_lengths = " + json.dumps(lengths))
    lines.append(f"backup_existing = {'true' if proposal.get('backup_existing') else 'false'}")
    lines.append("prefer_surround_audio = "
                 f"{'true' if proposal.get('prefer_surround_audio') else 'false'}")
    return "\n".join(lines) + "\n"


def append_series_config(cfg: Config, source_folder: str, proposal: dict) -> Path:
    """Append a new [series."..."] table to config.toml, preserving the rest."""
    config_path = cfg.config_path or (cfg.base_dir / "config.toml")
    raw_bytes = config_path.read_bytes()
    text = raw_bytes.decode("utf-8")
    try:
        existing = tomllib.loads(text)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Current config.toml is not valid TOML: {exc}") from exc
    series = existing.get("series") or {}
    if source_folder in series:
        raise ValueError(f"Series '{source_folder}' already exists in config.toml.")
    block = format_series_table(source_folder, proposal)
    if text and not text.endswith("\n"):
        text += "\n"
    new_text = text + ("\n" if text else "") + block
    try:
        tomllib.loads(new_text)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Generated config block is invalid: {exc}") from exc
    tmp = config_path.with_name(config_path.name + ".tmp")
    tmp.write_text(new_text, encoding="utf-8", newline="")
    os.replace(tmp, config_path)
    return config_path
