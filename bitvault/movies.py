"""Movie detection, Plex matching and processing of individual movies."""

from __future__ import annotations

import difflib
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .analyzer import build_encode_args, duration_seconds, is_commentary_title, make_settings
from .config import Config
from .handbrake import run_encode
from .hbscan import scan_titles
from .metadata import sanitize_title_for_path
from .movie_mappings import get_movie_mapping, load_movie_mappings
from .power import AwakeGuard
from .probe import verify_output
from .state import StateStore
from .transfer import atomic_copy, permanent_delete, verify_size

ProgressCB = Callable[[dict], None] | None
StopCB = Callable[[], bool] | None
PauseCB = Callable[[], bool] | None


def _wait_while_paused(should_pause: PauseCB,
                       should_stop: StopCB = None) -> bool:
    while should_pause is not None and should_pause():
        if should_stop is not None and should_stop():
            return True
        time.sleep(0.5)
    return False

VIDEO_EXTS = {".mp4", ".mkv", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv"}
SOURCE_EXTS = {".iso", ".mkv", ".mp4", ".m2ts", ".avi", ".mov", ".ts", ".wmv", ".m4v"}
SKIP_DIRS = {
    "BDMV", "CERTIFICATE", "MAKEMKV", "AACS", "STREAM", "CLIPINF", "PLAYLIST",
    "AUXDATA", "BACKUP", "JAR", "META", "BDJO", "#recycle", "@eaDir", ".git",
    "$RECYCLE.BIN", "Plex Versions",
}


@dataclass
class PlexFolder:
    path: Path
    name: str
    files: list[Path] = field(default_factory=list)


@dataclass
class MovieTarget:
    plex_folder: Path
    old_path: Path | None
    target_path: Path
    backup_path: Path | None
    existing: bool = False


@dataclass
class MovieEntry:
    entry_id: str
    source: Path
    is_dir: bool
    display: str
    parts: list[str]
    target: MovieTarget | None
    info: str


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower().replace("&", " and ")
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _norm_alias(name: str) -> str:
    noyear = re.sub(r"\s*\(\d{4}\)\s*$", "", name).strip()
    return _norm(noyear)


def make_new_movie_target(cfg: Config, title: str, year: int | None) -> MovieTarget:
    """Build a Plex target for a new movie (folder does not need to exist yet)."""
    clean = sanitize_title_for_path(title)
    folder_name = f"{clean} ({year})" if year else clean
    plex_folder = cfg.paths.movies_dest / folder_name
    target_path = plex_folder / f"{folder_name}.mkv"
    return MovieTarget(plex_folder=plex_folder, old_path=None,
                       target_path=target_path, backup_path=None,
                       existing=target_path.exists())


def build_plex_index(cfg: Config) -> dict[str, list[PlexFolder]]:
    idx: dict[str, list[PlexFolder]] = {}
    root = cfg.paths.movies_dest
    if not root.exists():
        return idx
    for d in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not d.is_dir():
            continue
        files = sorted([p for p in d.iterdir()
                        if p.is_file() and p.suffix.lower() in VIDEO_EXTS],
                       key=lambda p: p.name.lower())
        if not files:
            files = sorted([p for p in d.rglob("*")
                            if p.is_file() and p.suffix.lower() in VIDEO_EXTS],
                           key=lambda p: str(p).lower())
        folder = PlexFolder(d, d.name, files)
        for alias in {_norm_alias(d.name), _norm(d.name)}:
            if alias:
                idx.setdefault(alias, []).append(folder)
    return idx


def _find_plex_folder(parts: list[str],
                      plex_index: dict[str, list[PlexFolder]]) -> tuple[PlexFolder | None, str]:
    candidates = [_norm_alias(p) for p in reversed(parts) if p]
    candidates = [c for c in candidates if c]
    match: PlexFolder | None = None
    for c in candidates:
        found = plex_index.get(c, [])
        unique = {str(f.path).lower(): f for f in found}
        if len(unique) == 1:
            match = next(iter(unique.values()))
            break
        if len(unique) > 1:
            return None, f"multiple Plex folders found for '{parts[-1]}'"
    if match is None:
        # Fuzzy fallback (only with high similarity and a unique winner)
        best: tuple[float, PlexFolder | None] = (0.0, None)
        scores: list[tuple[float, PlexFolder]] = []
        for c in candidates:
            for alias, folders in plex_index.items():
                if len(folders) != 1:
                    continue
                ratio = difflib.SequenceMatcher(None, c, alias).ratio()
                if ratio >= 0.93:
                    scores.append((ratio, folders[0]))
        uniq: dict[str, tuple[float, PlexFolder]] = {}
        for ratio, folder in scores:
            key = str(folder.path).lower()
            if key not in uniq or ratio > uniq[key][0]:
                uniq[key] = (ratio, folder)
        ranked = sorted(uniq.values(), key=lambda x: x[0], reverse=True)
        if ranked and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= 0.04):
            best = ranked[0]
        if best[1] is not None:
            match = best[1]
    if match is None:
        return None, "no matching Plex folder found"
    return match, ""


def _mapped_target(cfg: Config, mapping: dict | None) -> tuple[MovieTarget | None, str, bool]:
    """Return (target, info, handled) for a saved manual movie mapping."""
    if not isinstance(mapping, dict):
        return None, "", False
    mode = str(mapping.get("mode") or "").strip().lower()
    if mode in ("ignore", "skip", "bonus"):
        return None, "ignored", True
    if mode not in ("replace", "file"):
        return None, "", False
    rel = str(mapping.get("plex_file") or "").strip().replace("\\", "/")
    if not rel:
        return None, "invalid movie mapping (missing plex_file)", True
    raw_path = Path(rel)
    if raw_path.is_absolute():
        plex_file = raw_path
    else:
        rel_parts = [part for part in rel.split("/") if part not in ("", ".")]
        if any(part == ".." for part in rel_parts):
            return None, f"invalid movie mapping path: {rel}", True
        plex_file = cfg.paths.movies_dest.joinpath(*rel_parts)
    if not plex_file.is_file():
        return None, f"mapped Plex file not found: {rel}", True
    plex_folder = plex_file.parent
    if plex_file.suffix.lower() == ".mkv":
        return MovieTarget(plex_folder, None, plex_file, None, existing=True), \
            "already exists as MKV in Plex", True
    target_path = plex_file.with_suffix(".mkv")
    backup_path = cfg.paths.backup_dir / "Movies" / plex_folder.name / plex_file.name
    return MovieTarget(plex_folder, plex_file, target_path, backup_path), \
        f"replaces {plex_file.name} (manual mapping)", True


def _resolve_target(cfg: Config, parts: list[str], source_hint: str,
                    plex_index: dict[str, list[PlexFolder]]) -> tuple[MovieTarget | None, str]:
    match, err = _find_plex_folder(parts, plex_index)
    if match is None:
        return None, err or "no matching Plex folder found"
    files = match.files
    if not files:
        return None, "Plex folder has no video file"
    old: Path | None = None
    if len(files) == 1:
        old = files[0]
    else:
        text = " ".join(parts).lower()
        m = re.search(r"(?:disc|disk|part|cd)\s*(\d+)", text)
        if m:
            n = m.group(1)
            hits = [f for f in files
                    if re.search(rf"\b(?:part|disc|disk|cd)\s*{n}\b", f.stem.lower())]
            if len(hits) == 1:
                old = hits[0]
        if old is None:
            return None, (f"multiple Plex files ({len(files)}): "
                          f"{', '.join(f.name for f in files)}")
    if old is None:
        return None, "no existing Plex file found"
    if old.suffix.lower() == ".mkv":
        return MovieTarget(match.path, None, old, None, existing=True), \
            "already exists as MKV in Plex"
    target_path = old.with_suffix(".mkv")
    backup_path = cfg.paths.backup_dir / "Movies" / match.name / old.name
    return MovieTarget(match.path, old, target_path, backup_path), f"replaces {old.name}"


def find_movie_plex_files(cfg: Config, entry_id: str) -> list[Path]:
    """Return all Plex video files in the folder matched to a movie source entry."""
    rel = Path(*entry_id.replace("\\", "/").split("/"))
    src = cfg.paths.source_root / rel
    parts = list(rel.parts) if src.is_dir() else list(rel.parts[:-1])
    match, _err = _find_plex_folder(parts, build_plex_index(cfg))
    if match is None:
        return []
    return list(match.files)


def _walk_source(top: Path, rel_parts: list[str], depth: int,
                 out: list[tuple[Path, list[str]]]) -> None:
    try:
        children = list(top.iterdir())
    except OSError:
        return
    names = {c.name for c in children if c.is_dir()}
    if "BDMV" in names:
        out.append((top, rel_parts))
        return
    for c in sorted(children, key=lambda p: p.name.lower()):
        if c.is_file() and c.suffix.lower() in SOURCE_EXTS:
            out.append((c, rel_parts))
    if depth < 3:
        for c in sorted(children, key=lambda p: p.name.lower()):
            if (c.is_dir() and c.name not in SKIP_DIRS
                    and not c.name.startswith(".") and not c.name.startswith("#")):
                _walk_source(c, rel_parts + [c.name], depth + 1, out)


def scan_movie_entries(cfg: Config) -> list[MovieEntry]:
    """Scan the source share (excluding shows/ignored folders) and match movies to Plex."""
    root = cfg.paths.source_root
    if not root.exists():
        return []
    series_dirs = {k.lower() for k in cfg.series.keys()}
    ignore = {n.lower() for n in cfg.ignore_source_folders} | series_dirs
    plex_index = build_plex_index(cfg)
    mappings = load_movie_mappings(cfg)
    entries: list[MovieEntry] = []
    for top in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not top.is_dir():
            continue
        if top.name.startswith(".") or top.name.startswith("#"):
            continue
        if top.name.lower() in ignore:
            continue
        found: list[tuple[Path, list[str]]] = []
        _walk_source(top, [top.name], 1, found)
        for src, parts in found:
            try:
                rel = src.relative_to(root)
            except ValueError:
                continue
            entry_id = rel.as_posix()
            display = str(rel)
            is_dir = src.is_dir()
            if is_dir:
                display += " (Blu-ray folder)"
            mapping = get_movie_mapping(mappings, entry_id)
            handled = False
            target: MovieTarget | None = None
            info = ""
            if mapping:
                mode = str(mapping.get("mode") or "").strip().lower()
                if mode in ("ignore", "skip", "bonus"):
                    continue
                target, info, handled = _mapped_target(cfg, mapping)
            if not handled:
                target, info = _resolve_target(cfg, parts, display, plex_index)
            entries.append(MovieEntry(entry_id=entry_id, source=src, is_dir=is_dir,
                                      display=display, parts=parts, target=target,
                                      info=info))
    entries.sort(key=lambda e: e.display.lower())
    return entries


def resolve_movie(cfg: Config, entry_id: str) -> MovieEntry | None:
    rel = Path(*entry_id.replace("\\", "/").split("/"))
    root = cfg.paths.source_root
    src = root / rel
    if not src.exists():
        return None
    is_dir = src.is_dir()
    if not is_dir and src.suffix.lower() not in SOURCE_EXTS:
        return None
    if is_dir and not (src / "BDMV").is_dir():
        return None
    parts = list(rel.parts) if is_dir else list(rel.parts[:-1])
    display = str(rel) + (" (Blu-ray folder)" if is_dir else "")
    mapping = get_movie_mapping(load_movie_mappings(cfg), entry_id)
    if mapping:
        mode = str(mapping.get("mode") or "").strip().lower()
        if mode in ("ignore", "skip", "bonus"):
            return None
        target, info, handled = _mapped_target(cfg, mapping)
        if handled:
            return MovieEntry(entry_id=entry_id, source=src, is_dir=is_dir,
                              display=display, parts=parts, target=target, info=info)
    plex_index = build_plex_index(cfg)
    target, info = _resolve_target(cfg, parts, display, plex_index)
    return MovieEntry(entry_id=entry_id, source=src, is_dir=is_dir,
                      display=display, parts=parts, target=target, info=info)


def _choose_main_title(titles: list[dict], main_idx: int) -> dict | None:
    if main_idx:
        for t in titles:
            if int(t.get("Index", -1)) == int(main_idx):
                return t
    if not titles:
        return None
    non_commentary = [t for t in titles if not is_commentary_title(t)] or titles
    return max(non_commentary, key=duration_seconds)


def run_movie_entry(cfg: Config, entry_id: str, *, dry_run: bool,
                    hb: str, ffprobe: str, state: StateStore,
                    log=print, progress: ProgressCB = None,
                    should_stop: StopCB = None,
                    should_pause: PauseCB = None, keep_awake: bool = True,
                    metadata: dict | None = None) -> bool:
    """Run a movie job and keep the computer awake while it is working."""
    guard = AwakeGuard(keep_awake and not dry_run)
    if guard.start():
        log("Sleep prevention enabled: the computer will stay awake while this job runs.")
    try:
        return _run_movie_entry_impl(
            cfg, entry_id, dry_run=dry_run, hb=hb, ffprobe=ffprobe,
            state=state, log=log, progress=progress, should_stop=should_stop,
            should_pause=should_pause, metadata=metadata)
    finally:
        if guard.active:
            guard.stop()
            log("Sleep prevention released.")


def _run_movie_entry_impl(cfg: Config, entry_id: str, *, dry_run: bool,
                          hb: str, ffprobe: str, state: StateStore,
                          log=print, progress: ProgressCB = None,
                          should_stop: StopCB = None,
                          should_pause: PauseCB = None,
                          metadata: dict | None = None) -> bool:
    def emit(**kw) -> None:
        if progress is not None:
            try:
                progress(kw)
            except Exception:  # noqa: BLE001
                pass

    entry = resolve_movie(cfg, entry_id)
    if entry is None:
        log(f"ERROR: movie source not found: {entry_id}")
        return False
    log(f"Movie: {entry.display}")
    emit(event="job_start", total_episodes=1, discs=1, show=entry.display,
         mode="dry_run" if dry_run else "run")
    target = entry.target
    if metadata and metadata.get("title"):
        target = make_new_movie_target(cfg, str(metadata["title"]),
                                       metadata.get("year"))
        log(f"  metadata target: {target.target_path}")
    if target is None:
        msg = f"no unambiguous Plex target: {entry.info}"
        log(f"ERROR: {msg}")
        state.record_failure(entry.source, 0, entry_id, msg)
        emit(event="job_end", success=0, skipped=0, failures=1, stopped=False)
        return False
    if target.existing and target.target_path.exists():
        log(f"  [SKIP] {target.target_path.name} already exists in Plex.")
        if not dry_run:
            try:
                state.mark_done(entry.source, 0, target.target_path,
                                target.target_path.stat().st_size, 0.0)
            except OSError:
                pass
        emit(event="episode", status="skip", target=target.target_path.name,
             label=entry.display)
        emit(event="job_end", success=0, skipped=1, failures=0, stopped=False)
        return True
    if _wait_while_paused(should_pause, should_stop):
        log("Stop requested while paused before the movie starts.")
        emit(event="job_end", success=0, skipped=0, failures=0, stopped=True)
        return False
    if should_stop is not None and should_stop():
        log("Stop requested before the movie starts.")
        emit(event="job_end", success=0, skipped=0, failures=0, stopped=True)
        return False

    safe_name = re.sub(r'[<>:"/\\|?*]', "_", target.plex_folder.name).strip()
    scan_log = (cfg.paths.log_dir / "Movies" / "_scans"
                / f"{safe_name}__{entry.source.stem}.scan.log")
    try:
        titles, main_idx = scan_titles(hb, entry.source, log_path=scan_log)
    except Exception as exc:  # noqa: BLE001
        log(f"  [FAIL] HandBrake scan: {exc}")
        state.record_failure(entry.source, 0, target.target_path, str(exc))
        emit(event="job_end", success=0, skipped=0, failures=1, stopped=False)
        return False
    title = _choose_main_title(titles, main_idx)
    if title is None:
        log("  [FAIL] no suitable title found in source.")
        state.record_failure(entry.source, 0, target.target_path, "no title")
        emit(event="job_end", success=0, skipped=0, failures=1, stopped=False)
        return False
    title_idx = int(title.get("Index", 1))
    dur = duration_seconds(title)
    settings = make_settings(title, cfg.encoding, cfg.audio, cfg.subtitles)
    log(f"  [{'DRY-RUN' if dry_run else 'ENCODE'}] {entry.display}  T{title_idx} "
        f"({int(dur // 60):02d}:{int(dur % 60):02d})  ->  {target.target_path}")
    log(f"      video: {settings.encoder} RF {settings.quality:g} "
        f"preset {settings.preset} ({settings.resolution_class})")
    log("      audio: " + " | ".join(
        f"#{a.input_track} {a.encoder} {a.bitrate}k {a.mixdown} '{a.name}'"
        for a in settings.audio_outputs))
    log(f"      subtitles: {len(settings.subtitle_tracks)} track(s); "
        f"chapters: {settings.chapters}")
    if target.old_path is not None:
        log(f"      replaces: {target.old_path.name}"
            + (f"  (backup -> {target.backup_path})" if target.backup_path else ""))
    if dry_run:
        emit(event="episode", status="dry", target=target.target_path.name,
             label=entry.display)
        emit(event="job_end", success=0, skipped=0, failures=0, stopped=False)
        return True

    if _wait_while_paused(should_pause, should_stop):
        log("Stop requested while paused before encoding.")
        emit(event="job_end", success=0, skipped=0, failures=0, stopped=True)
        return False

    work_dir = cfg.paths.work_dir / "work" / "Movies" / safe_name
    out_dir = work_dir / "out"
    local_src: Path | None = None
    actual_source = entry.source
    out_path = out_dir / target.target_path.name
    log_path = cfg.paths.log_dir / "Movies" / safe_name / (target.target_path.stem + ".log")
    try:
        if entry.source.is_file():
            local_src = work_dir / "source" / entry.source.name
            log("  copying source locally...")
            atomic_copy(entry.source, local_src)
            actual_source = local_src
        else:
            log("  (Blu-ray folder is read directly from the NAS)")
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            if out_path.exists():
                out_path.unlink()
        except OSError:
            pass
        args = build_encode_args(
            hb, actual_source, title_idx, out_path, settings, cfg.encoding,
            srt_codeset=cfg.subtitles.srt_codeset)
        log(f"  encoding ({settings.encoder}, RF {settings.quality:g}, "
            f"preset {settings.preset})...")
        rc, elapsed = run_encode(hb, args, log_path, cwd=out_dir)
        if rc != 0:
            raise RuntimeError(f"HandBrakeCLI exit code {rc} (see {log_path})")
        errors = verify_output(
            ffprobe, out_path, dur, settings.video_codec_family,
            len(settings.audio_outputs), len(settings.subtitle_tracks),
            tolerance_sec=cfg.encoding.duration_tolerance_seconds,
            expected_chapters=settings.chapters)
        if errors:
            raise RuntimeError("local verification: " + "; ".join(errors))
        if target.old_path is not None and target.old_path.exists() and target.backup_path:
            atomic_copy(target.old_path, target.backup_path)
            verify_size(target.backup_path, target.old_path.stat().st_size)
        local_size = out_path.stat().st_size
        atomic_copy(out_path, target.target_path)
        verify_size(target.target_path, local_size)
        remote_errors = verify_output(
            ffprobe, target.target_path, dur, settings.video_codec_family,
            len(settings.audio_outputs), len(settings.subtitle_tracks),
            tolerance_sec=cfg.encoding.duration_tolerance_seconds,
            expected_chapters=settings.chapters)
        if remote_errors:
            raise RuntimeError("remote verification: " + "; ".join(remote_errors))
        if target.old_path is not None and target.old_path.exists():
            target.old_path.unlink()
        state.mark_done(entry.source, title_idx, target.target_path,
                        target.target_path.stat().st_size, dur)
        permanent_delete(work_dir)
        if cfg.delete_backups_on_success and target.backup_path is not None:
            freed = permanent_delete(target.backup_path.parent)
            if freed:
                log(f"  backup permanently deleted ({freed / (1024 * 1024):.1f} MB freed).")
        log(f"  [OK] {target.target_path.name} placed "
            f"({local_size / (1024 * 1024):.1f} MB, encode {elapsed:.0f}s)"
            + (f"; old file backed up: {target.backup_path}"
               if target.backup_path else ""))
        emit(event="episode", status="ok", target=target.target_path.name,
             label=entry.display)
        emit(event="job_end", success=1, skipped=0, failures=0, stopped=False)
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"  [FAIL] {exc}")
        state.record_failure(entry.source, title_idx, target.target_path, str(exc))
        permanent_delete(work_dir)
        emit(event="episode", status="fail", target=target.target_path.name,
             label=entry.display)
        emit(event="job_end", success=0, skipped=0, failures=1, stopped=False)
        return False
