"""Planning of series discs to Plex episodes (e.g. Friends)."""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field
from pathlib import Path

from .analyzer import duration_seconds, is_commentary_title
from .config import Config, SeriesConfig

EP_RE = re.compile(r"[Ss](\d{1,2})[Ee](\d{1,2})(?:-E(\d{1,2}))?")
SEASON_DIR_RE = re.compile(r"^Season\s+0*(\d+)\b", re.I)
DISC_RE = re.compile(r"Dis[ck]\s+(\d+)\s*\((\d+)\s*-\s*(\d+)\)", re.I)
SEASON_RE = re.compile(r"\b(?:season|serie|seizoen)\s+0*(\d+)", re.I)
PART_RE = re.compile(r"\bpart\s+0*(\d+)", re.I)
DISC_NUM_RE = re.compile(r"\bdis[ck]\s+0*(\d+)", re.I)
AUTO_MEDIA_EXTS = {".iso", ".mkv", ".mp4"}
EXTRAS_DIRS = {
    "Featurettes", "Other", "Interviews", "Behind The Scenes", "Deleted Scenes",
    "Scenes", "Shorts", "Trailers", "Bonus",
}
VIDEO_EXTS = {".mp4", ".mkv", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv"}
SOURCE_EXTS = {".iso", ".mkv", ".mp4", ".m2ts"}


class PlanningError(RuntimeError):
    pass


@dataclass
class DestFile:
    path: Path
    season: int
    ep_start: int
    ep_end: int


@dataclass
class DestShowIndex:
    season_dirs: dict[int, Path] = field(default_factory=dict)
    files: list[DestFile] = field(default_factory=list)
    season_max: dict[int, int] = field(default_factory=dict)


@dataclass
class EpisodeTask:
    title: dict
    duration: float
    season: int
    ep_start: int
    ep_end: int
    target: Path
    old_paths: list[Path] = field(default_factory=list)
    backup_paths: list[Path] = field(default_factory=list)
    action: str = "encode"  # "encode" of "skip_existing"
    source_path: Path | None = None


@dataclass
class DiscJob:
    number: int
    folder: Path
    label: str
    start: int
    end: int
    source: Path
    local_copy: Path
    tasks: list[EpisodeTask] = field(default_factory=list)
    season: int | None = None


def parse_episode_name(stem: str) -> tuple[int, int, int] | None:
    m = EP_RE.search(stem)
    if not m:
        return None
    s = int(m.group(1))
    e1 = int(m.group(2))
    e2 = int(m.group(3)) if m.group(3) else e1
    return s, e1, e2


def scan_dest_show(show_dir: Path) -> DestShowIndex:
    idx = DestShowIndex()
    if not show_dir.exists():
        return idx
    for p in show_dir.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(show_dir).parts
        if any(part in EXTRAS_DIRS or part.lower().startswith("plex versions")
               for part in rel_parts[:-1]):
            continue
        if p.suffix.lower() not in VIDEO_EXTS:
            continue
        parsed = parse_episode_name(p.stem)
        if not parsed:
            continue
        s, e1, e2 = parsed
        idx.season_dirs.setdefault(s, p.parent)
        idx.files.append(DestFile(p, s, e1, e2))
        idx.season_max[s] = max(idx.season_max.get(s, 0), e2)
    return idx


def build_cumulative(season_max: dict[int, int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for s in sorted(season_max):
        for ep in range(1, season_max[s] + 1):
            out.append((s, ep))
    return out


def completed_episodes(dest_index: DestShowIndex) -> set[tuple[int, int]]:
    """Return (season, episode) pairs already present as HEVC-era .mkv targets.

    Old .mp4 files are intentionally ignored: those still need to be replaced.
    Multi-episode files such as S01E16-E17.mkv cover their whole range.
    """
    done: set[tuple[int, int]] = set()
    for f in dest_index.files:
        if f.path.suffix.lower() != ".mkv":
            continue
        for ep in range(f.ep_start, f.ep_end + 1):
            done.add((f.season, ep))
    return done


def missing_episodes(dest_index: DestShowIndex,
                     episodes: list[tuple[int, int]]) -> list[tuple[int, int]]:
    done = completed_episodes(dest_index)
    return [ep for ep in episodes if ep not in done]


def all_episodes_complete(dest_index: DestShowIndex,
                          episodes: list[tuple[int, int]]) -> bool:
    return bool(episodes) and not missing_episodes(dest_index, episodes)


def auto_show_complete(dest_index: DestShowIndex) -> bool:
    """For disc_auto shows every existing destination episode is already .mkv."""
    return bool(dest_index.files) and all(
        f.path.suffix.lower() == ".mkv" for f in dest_index.files)


def discover_discs(cfg: Config, scfg: SeriesConfig,
                   max_discs: int | None = None,
                   only_discs: set[int] | None = None) -> list[DiscJob]:
    if scfg.strategy == "disc_auto":
        return _discover_auto_discs(cfg, scfg, max_discs=max_discs,
                                    only_discs=only_discs)
    src_dir = cfg.paths.source_root / scfg.source_folder
    if not src_dir.exists():
        raise PlanningError(f"Source folder does not exist: {src_dir}")
    discs: list[DiscJob] = []
    for d in sorted(src_dir.iterdir(), key=lambda x: x.name.lower()):
        if not d.is_dir():
            continue
        m = DISC_RE.search(d.name)
        if not m:
            continue
        if any(lbl and lbl in d.name.lower() for lbl in scfg.skip_disc_labels):
            continue
        num, start, end = int(m.group(1)), int(m.group(2)), int(m.group(3))
        media = [p for p in d.iterdir()
                 if p.is_file() and p.suffix.lower() in SOURCE_EXTS]
        if len(media) != 1:
            raise PlanningError(
                f"Disc folder '{d}' has {len(media)} source files "
                f"({', '.join(p.name for p in media) or 'none'}); expected exactly 1.")
        source = media[0]
        local = (cfg.paths.work_dir / "work" / _safe_name(scfg.show)
                 / _safe_name(d.name) / source.name)
        discs.append(DiscJob(number=num, folder=d, label=d.name, start=start,
                             end=end, source=source, local_copy=local))
    discs.sort(key=lambda x: x.number)
    if only_discs:
        discs = [d for d in discs if d.number in only_discs]
    if max_discs is not None:
        discs = discs[:max_discs]
    return discs


def _safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()


def _discover_auto_discs(cfg: Config, scfg: SeriesConfig,
                         max_discs: int | None = None,
                         only_discs: set[int] | None = None) -> list[DiscJob]:
    """Discover every disc image/file in a show folder and sort it by season/part/disc."""
    src_dir = cfg.paths.source_root / scfg.source_folder
    if not src_dir.exists():
        raise PlanningError(f"Source folder does not exist: {src_dir}")
    rows: list[tuple[tuple, Path, str, int | None]] = []
    skip_upper = {"BDMV", "CERTIFICATE", "MAKEMKV", "STREAM", "PLAYLIST", "CLIPINF"}
    for p in sorted(src_dir.rglob("*"), key=lambda x: str(x).lower()):
        if not p.is_file() or p.suffix.lower() not in AUTO_MEDIA_EXTS:
            continue
        rel = p.relative_to(src_dir)
        parts = rel.parts[:-1]
        if any(
            part.startswith((".", "#")) or part.upper() in skip_upper
            or any(lbl and lbl in part.lower() for lbl in scfg.skip_disc_labels)
            for part in parts
        ):
            continue
        season: int | None = None
        partnum = 0
        discnum = 999
        for pn in parts:
            if season is None:
                m = SEASON_RE.search(pn)
                if m:
                    season = int(m.group(1))
            m = PART_RE.search(pn)
            if m:
                partnum = int(m.group(1))
            m = DISC_NUM_RE.search(pn)
            if m:
                discnum = int(m.group(1))
        label = " / ".join(parts) if parts else p.stem
        sort_key = (season if season is not None else -1, partnum, discnum,
                    label.lower(), p.name.lower())
        rows.append((sort_key, p, label, season))
    rows.sort(key=lambda r: r[0])
    discs: list[DiscJob] = []
    for idx, (_key, p, label, season) in enumerate(rows, start=1):
        local = (cfg.paths.work_dir / "work" / _safe_name(scfg.show)
                 / f"{idx:03d} {_safe_name(label)}" / p.name)
        discs.append(DiscJob(number=idx, folder=p.parent, label=label or p.stem,
                             start=0, end=0, source=p, local_copy=local,
                             season=season))
    if only_discs:
        discs = [d for d in discs if d.number in only_discs]
    if max_discs is not None:
        discs = discs[:max_discs]
    return discs


DURATION_TOLERANCE = 21.0  # seconds; source scan vs existing Plex duration difference
METADATA_MIN_TOLERANCE = 90.0  # seconds; metadata runtimes are rounded or vary by cut


def _metadata_tolerance(expected: float) -> float:
    return max(METADATA_MIN_TOLERANCE, expected * 0.06)


def _expected_for_file(f: DestFile, dest_durations: dict[Path, float],
                       metadata_runtimes: dict[tuple[int, int], float] | None
                       ) -> tuple[float, float] | None:
    dd = dest_durations.get(f.path)
    if dd is not None:
        return dd, DURATION_TOLERANCE
    if metadata_runtimes:
        total = 0.0
        for ep in range(f.ep_start, f.ep_end + 1):
            rt = metadata_runtimes.get((f.season, ep))
            if rt is None:
                return None
            total += rt
        return total, _metadata_tolerance(total)
    return None


def destination_root(cfg: Config, scfg: SeriesConfig) -> Path:
    return cfg.paths.docs_dest if scfg.destination == "docs" else cfg.paths.series_dest


def destination_label(scfg: SeriesConfig) -> str:
    return "Documentaries" if scfg.destination == "docs" else "Series"


def _files_for_season(dest_index: DestShowIndex, season: int | None) -> list[DestFile]:
    if season is None:
        return list(dest_index.files)
    return [f for f in dest_index.files if f.season == season]


def prepare_auto_state(discs: list[DiscJob], dest_index: DestShowIndex,
                       match_by_duration: bool = False) -> dict:
    """Build per-season (or whole-show) queues of destination episodes for disc_auto."""
    seasons = {d.season for d in discs}
    state: dict = {}
    if match_by_duration:
        if None in seasons:
            state[None] = {"files": list(dest_index.files), "matched": set(),
                           "match": True}
        for s in sorted(x for x in seasons if x is not None):
            files = _files_for_season(dest_index, s)
            if not files:
                raise PlanningError(
                    f"Source season {s} has no matching episodes in the Plex library.")
            state[s] = {"files": files, "matched": set(), "match": True}
        return state
    if None in seasons:
        state[None] = {"units": build_cumulative(dest_index.season_max),
                       "files": list(dest_index.files)}
    for s in sorted(x for x in seasons if x is not None):
        if s not in dest_index.season_max:
            raise PlanningError(
                f"Source season {s} has no matching season in the Plex library.")
        state[s] = {"units": [(s, e) for e in range(1, dest_index.season_max[s] + 1)],
                    "files": _files_for_season(dest_index, s)}
    return state


def auto_remaining(state: dict) -> int:
    total = 0
    for g in state.values():
        if g.get("match"):
            total += len(g["files"]) - len(g["matched"])
        else:
            total += len(g["units"])
    return total


def make_task_for_episode(title: dict, dur: float, season: int, ep_start: int,
                          ep_end: int, dest_index: DestShowIndex,
                          backup_show_root: Path, scfg: SeriesConfig,
                          show_dir: Path) -> EpisodeTask:
    """Create a task for an explicit episode target (used for manual overrides)."""
    return _make_auto_task(title, dur, season, ep_start, ep_end, dest_index,
                           backup_show_root, scfg, show_dir)


def _old_paths_for_range(dest_index: DestShowIndex, season: int,
                         ep_start: int, ep_end: int) -> list[Path]:
    """All existing non-MKV Plex files overlapping an episode range."""
    out: list[Path] = []
    for f in dest_index.files:
        if f.season != season or f.path.suffix.lower() == ".mkv":
            continue
        if f.ep_start <= ep_end and f.ep_end >= ep_start and f.path not in out:
            out.append(f.path)
    return out


def _make_auto_task(title: dict, dur: float, season: int, ep_start: int,
                    ep_end: int, dest_index: DestShowIndex,
                    backup_show_root: Path, scfg: SeriesConfig,
                    show_dir: Path,
                    existing_file: DestFile | None = None) -> EpisodeTask:
    season_dir = dest_index.season_dirs.get(season) or (show_dir / f"Season {season:02d}")
    base_name = (f"{scfg.show} - S{season:02d}E{ep_start:02d}"
                 + (f"-E{ep_end:02d}" if ep_end > ep_start else ""))
    target = season_dir / (base_name + ".mkv")
    old_paths: list[Path] = []
    if existing_file is not None:
        if existing_file.path.suffix.lower() == ".mkv":
            target = existing_file.path
        else:
            old_paths = _old_paths_for_range(dest_index, season, ep_start, ep_end)
            if existing_file.path not in old_paths:
                old_paths.insert(0, existing_file.path)
    elif not target.exists():
        old_paths = _old_paths_for_range(dest_index, season, ep_start, ep_end)
    backup_paths: list[Path] = []
    if old_paths and scfg.backup_existing:
        backup_paths = [backup_show_root / season_dir.name / old.name
                        for old in old_paths]
    action = "skip_existing" if target.exists() else "encode"
    return EpisodeTask(title=title, duration=dur, season=season,
                       ep_start=ep_start, ep_end=ep_end, target=target,
                       old_paths=old_paths, backup_paths=backup_paths,
                       action=action)


def _sequential_plan(disc: DiscJob, cands: list[tuple[dict, float]],
                     scfg: SeriesConfig, group: dict,
                     dest_index: DestShowIndex, backup_show_root: Path,
                     show_dir: Path,
                     metadata_runtimes: dict[tuple[int, int], float] | None = None
                     ) -> tuple[list[EpisodeTask], list[tuple[int, int]]]:
    """Sequential unit mapping for one disc without mutating the group."""
    # Bonus/extras discs are skipped silently when there are no episode candidates.
    if scfg.prefer_surround_audio:
        cands = [(t, d) for t, d in cands
                 if any(int(a.get("ChannelCount") or 0) > 2
                        for a in (t.get("AudioList") or []))]
    if not cands:
        return [], []
    # Multi-angle DVDs can list the same title sequence twice; keep the first half.
    if len(cands) >= 4 and len(cands) % 2 == 0:
        half = len(cands) // 2
        if all(abs(cands[i][1] - cands[i + half][1]) <= 1.0 for i in range(half)):
            cands = cands[:half]
    if not cands:
        return [], []
    durs = [d for _, d in cands]
    if scfg.typical_episode_minutes and scfg.typical_episode_minutes > 0:
        base = scfg.typical_episode_minutes * 60.0
    elif metadata_runtimes:
        remaining_rts = [metadata_runtimes[(s, e)] for s, e in group["units"]
                         if (s, e) in metadata_runtimes]
        base = statistics.median(remaining_rts) if remaining_rts else statistics.median(durs)
    else:
        base = statistics.median(durs)
    units = [max(1, int(round(d / base))) for d in durs]
    if scfg.use_disc_label_counts:
        m = DISC_RE.search(disc.folder.name) or DISC_RE.search(disc.label)
        if m:
            expected = int(m.group(3)) - int(m.group(2)) + 1
            kept: list[tuple[tuple[dict, float], int]] = []
            cum = 0
            for item, u in zip(cands, units):
                if cum >= expected:
                    break
                if cum + u > expected:
                    raise PlanningError(
                        f"Disc {disc.label}: episode units exceed label range "
                        f"({expected} expected, got {cum + u}).")
                kept.append((item, u))
                cum += u
            if cum != expected:
                raise PlanningError(
                    f"Disc {disc.label}: found {cum} episode units, label expects {expected}.")
            cands = [x[0] for x in kept]
            units = [x[1] for x in kept]
    if not cands:
        return [], []
    units_list = group["units"]
    total_units = sum(units)
    remaining = len(units_list)
    if total_units > remaining:
        detail = ", ".join(
            f"T{t.get('Index')}={d:.0f}s(x{u})" for (t, d), u in zip(cands, units))
        raise PlanningError(
            f"Disc {disc.label}: source has {total_units} episode unit(s) but only "
            f"{remaining} destination episode(s) remain ({detail}).")
    tasks: list[EpisodeTask] = []
    used: list[tuple[int, int]] = []
    cursor = 0
    for (title, dur), u in zip(cands, units):
        eps = units_list[cursor:cursor + u]
        if len(eps) != u:
            raise PlanningError(
                f"Disc {disc.label}: not enough destination episodes for "
                f"T{title.get('Index')}.")
        seasons = {s for s, _ in eps}
        if len(seasons) != 1:
            raise PlanningError(
                f"Disc {disc.label}: title {title.get('Index')} crosses seasons.")
        season = eps[0][0]
        ep_start, ep_end = eps[0][1], eps[-1][1]
        tasks.append(_make_auto_task(title, dur, season, ep_start, ep_end,
                                     dest_index, backup_show_root, scfg, show_dir))
        used.extend(eps)
        cursor += u
    return tasks, used


def _duration_fallback_plan(disc: DiscJob, cands: list[tuple[dict, float]],
                            group: dict, dest_index: DestShowIndex,
                            backup_show_root: Path, scfg: SeriesConfig,
                            show_dir: Path,
                            dest_durations: dict[Path, float],
                            metadata_runtimes: dict[tuple[int, int], float] | None = None
                            ) -> tuple[list[EpisodeTask], set[tuple[int, int]]]:
    """Fallback: match source titles to remaining episodes/Plex files by duration."""
    if not dest_durations and not metadata_runtimes:
        return [], set()
    remaining_units = set(group["units"])
    # Each entry: (season, ep_start, ep_end, episode_pairs, expected, tolerance,
    #              existing DestFile or None, used flag).
    available: list[dict] = []
    covered_eps: set[tuple[int, int]] = set()
    for f in group.get("files") or []:
        file_eps = {(f.season, ep) for ep in range(f.ep_start, f.ep_end + 1)}
        if not (file_eps & remaining_units):
            continue
        covered_eps.update(file_eps)
        expected_info = _expected_for_file(f, dest_durations, metadata_runtimes)
        if expected_info is None:
            continue
        expected, tol = expected_info
        available.append({
            "season": f.season, "ep_start": f.ep_start, "ep_end": f.ep_end,
            "eps": file_eps, "expected": expected, "tol": tol,
            "existing": f, "used": False,
        })
    if metadata_runtimes:
        for season, ep in sorted(remaining_units - covered_eps):
            rt = metadata_runtimes.get((season, ep))
            if rt is None or rt <= 0:
                continue
            available.append({
                "season": season, "ep_start": ep, "ep_end": ep,
                "eps": {(season, ep)}, "expected": rt,
                "tol": _metadata_tolerance(rt), "existing": None, "used": False,
            })
    if not available:
        return [], set()
    used_eps: set[tuple[int, int]] = set()
    tasks: list[EpisodeTask] = []
    for title, dur in cands:
        best: dict | None = None
        best_diff = 1e18
        for entry in available:
            if entry["used"]:
                continue
            diff = abs(dur - float(entry["expected"]))
            if diff <= float(entry["tol"]) and diff < best_diff:
                best_diff = diff
                best = entry
        if best is not None:
            best["used"] = True
            used_eps.update(set(best["eps"]) & remaining_units)
            tasks.append(_make_auto_task(
                title, dur, int(best["season"]), int(best["ep_start"]),
                int(best["ep_end"]), dest_index, backup_show_root, scfg,
                show_dir, existing_file=best["existing"]))
    return tasks, used_eps


def _dest_file_for_task(task: EpisodeTask,
                        group: dict) -> DestFile | None:
    for f in group.get("files") or []:
        if (f.season == task.season and f.ep_start <= task.ep_start
                and f.ep_end >= task.ep_end):
            return f
    return None


def _expected_for_task(task: EpisodeTask, group: dict,
                       dest_durations: dict[Path, float],
                       metadata_runtimes: dict[tuple[int, int], float] | None = None
                       ) -> tuple[float, float] | None:
    f = _dest_file_for_task(task, group)
    if f is not None:
        info = _expected_for_file(f, dest_durations, metadata_runtimes)
        if info is not None:
            return info
    if metadata_runtimes:
        total = 0.0
        for ep in range(task.ep_start, task.ep_end + 1):
            rt = metadata_runtimes.get((task.season, ep))
            if rt is None:
                return None
            total += rt
        return total, _metadata_tolerance(total)
    return None


def _fit_score(tasks: list[EpisodeTask], group: dict,
               dest_durations: dict[Path, float],
               metadata_runtimes: dict[tuple[int, int], float] | None = None
               ) -> tuple[list[float], int, int]:
    """Return duration differences, unknown count and out-of-tolerance count."""
    diffs: list[float] = []
    unknown = 0
    bad = 0
    for task in tasks:
        info = _expected_for_task(task, group, dest_durations, metadata_runtimes)
        if info is None:
            unknown += 1
            continue
        expected, tol = info
        diff = abs(task.duration - expected)
        diffs.append(diff)
        if diff > tol:
            bad += 1
    return diffs, unknown, bad


def plan_auto_disc_tasks(disc: DiscJob, titles: list[dict],
                         dest_index: DestShowIndex, auto_state: dict,
                         backup_show_root: Path, scfg: SeriesConfig,
                         show_dir: Path,
                         dest_durations: dict[Path, float] | None = None,
                         match_by_duration: bool = False,
                         metadata_runtimes: dict[tuple[int, int], float] | None = None
                         ) -> list[EpisodeTask]:
    """Map a disc's episode titles to destination episodes.

    Default: sequential mapping using duration-based episode units, with an
    automatic duration-matching fallback when sequential mapping fails (e.g.
    because a disc contains episode-length extras) or clearly mismatches the
    existing Plex durations. With match_by_duration=True: titles are always
    matched to existing Plex files by duration.
    """
    cands = select_candidates(titles, scfg)
    group = auto_state.get(disc.season)
    if group is None:
        raise PlanningError(f"Disc {disc.label}: no auto-mapping group for season {disc.season}.")

    if match_by_duration:
        durations = dest_durations or {}
        tasks: list[EpisodeTask] = []
        for title, dur in cands:
            best: DestFile | None = None
            best_diff = 1e18
            best_tol = DURATION_TOLERANCE
            for f in group["files"]:
                key = str(f.path)
                if key in group["matched"]:
                    continue
                expected_info = _expected_for_file(f, durations, metadata_runtimes)
                if expected_info is None:
                    continue
                dd, tol = expected_info
                diff = abs(dur - dd)
                if diff <= tol and diff < best_diff:
                    best_diff = diff
                    best_tol = tol
                    best = f
            if best is not None and best_diff <= best_tol:
                group["matched"].add(str(best.path))
                tasks.append(_make_auto_task(
                    title, dur, best.season, best.ep_start, best.ep_end,
                    dest_index, backup_show_root, scfg, show_dir,
                    existing_file=best))
        return tasks

    seq_error: PlanningError | None = None
    seq_tasks: list[EpisodeTask] = []
    seq_used: list[tuple[int, int]] = []
    try:
        seq_tasks, seq_used = _sequential_plan(
            disc, cands, scfg, group, dest_index, backup_show_root, show_dir,
            metadata_runtimes=metadata_runtimes)
    except PlanningError as exc:
        seq_error = exc

    durations = dest_durations or {}
    use_fallback = seq_error is not None
    precomputed_fallback: tuple[list[EpisodeTask], set[tuple[int, int]]] | None = None
    if seq_error is None and seq_tasks and (durations or metadata_runtimes):
        seq_diffs, unknown, seq_bad = _fit_score(
            seq_tasks, group, durations, metadata_runtimes)
        if not unknown and seq_bad > 0:
            # Sequential mapping disagrees with known durations; try duration
            # matching (Plex durations and/or metadata runtimes) and keep it
            # when it fits better.
            fb_tasks, fb_used = _duration_fallback_plan(
                disc, cands, group, dest_index, backup_show_root, scfg,
                show_dir, durations, metadata_runtimes=metadata_runtimes)
            if fb_tasks:
                fb_diffs, _fb_unknown, fb_bad = _fit_score(
                    fb_tasks, group, durations, metadata_runtimes)
                seq_avg = (sum(seq_diffs) / len(seq_diffs)) if seq_diffs else 1e18
                fb_avg = (sum(fb_diffs) / len(fb_diffs)) if fb_diffs else 1e18
                if fb_bad < seq_bad or (fb_bad == seq_bad and fb_avg < seq_avg):
                    use_fallback = True
                    precomputed_fallback = (fb_tasks, fb_used)

    if use_fallback:
        if precomputed_fallback is not None:
            fb_tasks, fb_used = precomputed_fallback
        else:
            fb_tasks, fb_used = _duration_fallback_plan(
                disc, cands, group, dest_index, backup_show_root, scfg,
                show_dir, durations, metadata_runtimes=metadata_runtimes)
        if fb_tasks:
            group["units"] = [u for u in group["units"] if u not in fb_used]
            return fb_tasks
        if seq_error is not None:
            raise seq_error

    used = set(seq_used)
    group["units"] = [u for u in group["units"] if u not in used]
    return seq_tasks


def select_candidates(titles: list[dict], scfg: SeriesConfig) -> list[tuple[dict, float]]:
    min_s = scfg.min_episode_minutes * 60.0
    max_s = scfg.max_episode_minutes * 60.0
    cands: list[tuple[dict, float]] = []
    for t in titles:
        dur = duration_seconds(t)
        if dur < min_s or dur > max_s:
            continue
        auds = t.get("AudioList") or []
        if not auds:
            continue
        if is_commentary_title(t):
            continue
        cands.append((t, dur))
    # Bonus featurettes on some discs have stereo audio; real episodes
    # have surround audio. If there are surround candidates, drop stereo ones.
    if scfg.prefer_surround_audio and cands:
        def has_surround(t: dict) -> bool:
            return any(int((a.get("ChannelCount") or 0)) > 2
                       for a in (t.get("AudioList") or []))
        surround = [(t, d) for t, d in cands if has_surround(t)]
        if surround:
            cands = surround
    return cands


def plan_disc_tasks(disc: DiscJob, titles: list[dict],
                    dest_index: DestShowIndex,
                    cumulative: list[tuple[int, int]],
                    backup_show_root: Path, scfg: SeriesConfig,
                    show_dir: Path) -> list[EpisodeTask]:
    if disc.end > len(cumulative):
        raise PlanningError(
            f"Disc {disc.label}: range {disc.start}-{disc.end} falls outside the "
            f"existing Plex episodes (total {len(cumulative)}).")
    cands = select_candidates(titles, scfg)
    if not cands:
        raise PlanningError(f"Disc {disc.label}: no episode titles found.")
    durs = [d for _, d in cands]
    base = statistics.median(durs)
    units = [max(1, int(round(d / base))) for d in durs]
    expected = disc.end - disc.start + 1
    if sum(units) != expected:
        detail = ", ".join(
            f"T{t.get('Index')}={d:.0f}s(x{u})" for (t, d), u in zip(cands, units))
        raise PlanningError(
            f"Disc {disc.label}: titles cover {sum(units)} episodes, "
            f"expected {expected} ({disc.start}-{disc.end}). Candidates: {detail}")
    tasks: list[EpisodeTask] = []
    pos = disc.start
    for (title, dur), u in zip(cands, units):
        eps = cumulative[pos - 1: pos - 1 + u]
        if len(eps) != u:
            raise PlanningError(f"Disc {disc.label}: not enough episodes in range.")
        seasons = {s for s, _ in eps}
        if len(seasons) != 1:
            raise PlanningError(
                f"Disc {disc.label}: title {title.get('Index')} spans multiple seasons.")
        season = eps[0][0]
        ep_start, ep_end = eps[0][1], eps[-1][1]
        season_dir = dest_index.season_dirs.get(season) or (show_dir / f"Season {season:02d}")
        base_name = (f"{scfg.show} - S{season:02d}E{ep_start:02d}"
                     + (f"-E{ep_end:02d}" if ep_end > ep_start else ""))
        target = season_dir / (base_name + ".mkv")
        old_paths: list[Path] = []
        if not target.exists():
            old_paths = _old_paths_for_range(dest_index, season, ep_start, ep_end)
        backup_paths: list[Path] = []
        if old_paths and scfg.backup_existing:
            backup_paths = [backup_show_root / season_dir.name / old.name
                            for old in old_paths]
        action = "skip_existing" if target.exists() else "encode"
        tasks.append(EpisodeTask(title=title, duration=dur, season=season,
                                 ep_start=ep_start, ep_end=ep_end, target=target,
                                 old_paths=old_paths, backup_paths=backup_paths,
                                 action=action))
        pos += u
    if pos != disc.end + 1:
        raise PlanningError(f"Disc {disc.label}: not all episodes were assigned.")
    return tasks
