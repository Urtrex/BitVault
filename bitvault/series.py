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
    old_path: Path | None
    backup_path: Path | None
    action: str  # "encode" of "skip_existing"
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


def discover_discs(cfg: Config, scfg: SeriesConfig,
                   max_discs: int | None = None,
                   only_discs: set[int] | None = None) -> list[DiscJob]:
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
        old_path: Path | None = None
        if not target.exists():
            for f in dest_index.files:
                if (f.season == season and f.ep_start == ep_start
                        and f.ep_end == ep_end and f.path.suffix.lower() == ".mp4"):
                    old_path = f.path
                    break
        backup_path = None
        if old_path is not None and scfg.backup_existing:
            backup_path = backup_show_root / season_dir.name / old_path.name
        action = "skip_existing" if target.exists() else "encode"
        tasks.append(EpisodeTask(title=title, duration=dur, season=season,
                                 ep_start=ep_start, ep_end=ep_end, target=target,
                                 old_path=old_path, backup_path=backup_path,
                                 action=action))
        pos += u
    if pos != disc.end + 1:
        raise PlanningError(f"Disc {disc.label}: not all episodes were assigned.")
    return tasks
