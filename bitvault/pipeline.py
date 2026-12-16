"""Execution of series jobs: dry-run reports and real processing."""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .analyzer import EncodeSettings, build_encode_args, duration_seconds, make_settings
from .cache import MediaCache, ffprobe_duration_cached, scan_titles_cached
from .config import Config, SeriesConfig
from .handbrake import run_encode
from .metadata import fetch_episode_runtimes
from .overrides import apply_overrides, load_overrides
from .power import AwakeGuard
from .probe import verify_output
from .report import write_job_reports
from .series import (
    DISC_RE, DestShowIndex, DiscJob, EpisodeTask, PlanningError,
    all_episodes_complete, auto_remaining, auto_show_complete, build_cumulative,
    destination_label, destination_root, discover_discs, plan_auto_disc_tasks,
    plan_disc_tasks, prepare_auto_state, scan_dest_show,
)
from .state import StateStore
from .transfer import atomic_copy, permanent_delete, verify_size

ProgressCB = Callable[[dict], None] | None
StopCB = Callable[[], bool] | None
PauseCB = Callable[[], bool] | None


def _wait_while_paused(should_pause: PauseCB,
                       should_stop: StopCB = None) -> bool:
    """Block while should_pause() is true; return True if stop was requested."""
    while should_pause is not None and should_pause():
        if should_stop is not None and should_stop():
            return True
        time.sleep(0.5)
    return False

FILE_EXTS = {".mkv", ".mp4", ".m2ts", ".avi", ".mov", ".ts", ".wmv", ".m4v"}


def _safe(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()


def _natkey(text: str) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text)]


@dataclass
class EncodeResult:
    task: EpisodeTask
    settings: EncodeSettings
    out_path: Path
    log_path: Path
    ok: bool
    elapsed: float
    errors: list[str]
    local_src: Path | None = None


def _encode_one(cfg: Config, hb: str, ffprobe: str, disc: DiscJob,
                task: EpisodeTask, out_dir: Path, log_dir: Path) -> EncodeResult:
    settings = make_settings(task.title, cfg.encoding, cfg.audio, cfg.subtitles)
    out_path = out_dir / task.target.name
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if out_path.exists():
            out_path.unlink()
    except OSError:
        pass
    log_path = log_dir / (task.target.stem + ".log")
    args = build_encode_args(
        hb, disc.local_copy, int(task.title.get("Index", 0)), out_path,
        settings, cfg.encoding, srt_codeset=cfg.subtitles.srt_codeset)
    rc, elapsed = run_encode(hb, args, log_path, cwd=out_dir)
    errors: list[str] = []
    if rc != 0:
        errors.append(f"HandBrakeCLI exitcode {rc}")
    else:
        errors.extend(verify_output(
            ffprobe, out_path, task.duration, settings.video_codec_family,
            len(settings.audio_outputs), len(settings.subtitle_tracks),
            tolerance_sec=cfg.encoding.duration_tolerance_seconds,
            expected_chapters=settings.chapters))
    return EncodeResult(task=task, settings=settings, out_path=out_path,
                        log_path=log_path, ok=not errors, elapsed=elapsed,
                        errors=errors)


def _encode_file_one(cfg: Config, hb: str, ffprobe: str,
                     task: EpisodeTask, local_src: Path, out_dir: Path,
                     log_dir: Path) -> EncodeResult:
    """Copy the source locally, encode and verify (for separate MKV/MP4 sources)."""
    settings = make_settings(task.title, cfg.encoding, cfg.audio, cfg.subtitles)
    out_path = out_dir / task.target.name
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        if out_path.exists():
            out_path.unlink()
    except OSError:
        pass
    log_path = log_dir / (task.target.stem + ".log")
    errors: list[str] = []
    elapsed = 0.0
    src = task.source_path
    if src is None:
        return EncodeResult(task, settings, out_path, log_path, False, 0.0,
                            ["source file unknown"], local_src)
    try:
        atomic_copy(src, local_src)
    except Exception as exc:  # noqa: BLE001
        return EncodeResult(task, settings, out_path, log_path, False, 0.0,
                            [f"local copy failed: {exc}"], local_src)
    args = build_encode_args(
        hb, local_src, int(task.title.get("Index", 1)), out_path, settings,
        cfg.encoding, srt_codeset=cfg.subtitles.srt_codeset)
    rc, elapsed = run_encode(hb, args, log_path, cwd=out_dir)
    if rc != 0:
        errors.append(f"HandBrakeCLI exitcode {rc}")
    else:
        errors.extend(verify_output(
            ffprobe, out_path, task.duration, settings.video_codec_family,
            len(settings.audio_outputs), len(settings.subtitle_tracks),
            tolerance_sec=cfg.encoding.duration_tolerance_seconds,
            expected_chapters=settings.chapters))
    return EncodeResult(task, settings, out_path, log_path, not errors, elapsed,
                        errors, local_src)


def _fmt_time(sec: float) -> str:
    sec = int(round(sec))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def describe_task(task: EpisodeTask, settings: EncodeSettings) -> list[str]:
    ep = f"S{task.season:02d}E{task.ep_start:02d}"
    if task.ep_end > task.ep_start:
        ep += f"-E{task.ep_end:02d}"
    action = "ALREADY EXISTS (skip)" if task.action == "skip_existing" else "ENCODE"
    lines = [
        f"  [{action}] {ep}  T{task.title.get('Index')} ({_fmt_time(task.duration)})"
        f"  ->  {task.target}",
        f"      video: {settings.encoder} RF {settings.quality:g}"
        f" preset {settings.preset} ({settings.resolution_class})",
    ]
    aud_parts = [
        f"#{a.input_track} {a.encoder} {a.bitrate}k {a.mixdown} '{a.name}'"
        for a in settings.audio_outputs
    ]
    subs = settings.subtitle_tracks
    lines.append("      audio: " + " | ".join(aud_parts))
    lines.append(f"      subtitles: {len(subs)} track(s)"
                 + (f" {subs}" if subs else "")
                 + f"; chapters: {settings.chapters}")
    if task.source_path is not None:
        lines.append(f"      source: {task.source_path.name}")
    if task.old_paths:
        names = ", ".join(p.name for p in task.old_paths)
        backup_dir = task.backup_paths[0].parent if task.backup_paths else None
        lines.append(f"      replaces: {names}"
                     + (f"  (backup -> {backup_dir})" if backup_dir else ""))
    return lines


def run_series(cfg: Config, scfg: SeriesConfig, *, dry_run: bool,
               hb: str, ffprobe: str, state: StateStore,
               log=print, max_discs: int | None = None,
               progress: ProgressCB = None,
               should_stop: StopCB = None,
               should_pause: PauseCB = None,
               only_discs: set[int] | None = None,
               cache: MediaCache | None = None) -> bool:
    report_events: list[dict] = []

    def emit(**kw) -> None:
        report_events.append(dict(kw))
        if kw.get("event") == "job_end":
            try:
                write_job_reports(cfg, scfg.show, dry_run, report_events, log)
            except Exception:  # noqa: BLE001
                pass
        if progress is not None:
            try:
                progress(kw)
            except Exception:  # noqa: BLE001
                pass

    show_dir = destination_root(cfg, scfg) / scfg.show
    backup_show_root = cfg.paths.backup_dir / destination_label(scfg) / scfg.show
    dest_index = scan_dest_show(show_dir)
    overrides = load_overrides(cfg)
    if dest_index.season_max:
        cumulative = build_cumulative(dest_index.season_max)
        log(f"Show '{scfg.show}': found {len(cumulative)} episodes in Plex "
            f"({len(dest_index.season_dirs)} season(s)).")
    elif scfg.season_lengths:
        cumulative = []
        for s_idx, length in enumerate(scfg.season_lengths, start=1):
            for ep in range(1, length + 1):
                cumulative.append((s_idx, ep))
        log(f"Show '{scfg.show}': new show, {len(cumulative)} episodes expected "
            f"from season_lengths.")
    else:
        log(f"ERROR: no existing episodes found in {show_dir} and no season_lengths configured.")
        return False
    is_auto = scfg.strategy == "disc_auto"
    if is_auto and scfg.match_by_duration:
        complete = auto_show_complete(dest_index)
    else:
        complete = all_episodes_complete(dest_index, cumulative)
    if complete:
        emit(event="job_start", total_episodes=len(cumulative), discs=0,
             show=scfg.show, mode="dry_run" if dry_run else "run")
        log(f"Show '{scfg.show}': all {len(cumulative)} episode(s) already present "
            f"as MKV; skipping show without copying or scanning discs.")
        emit(event="episode", status="skip",
             target=f"all {len(cumulative)} episode(s) already complete",
             label="", units=len(cumulative))
        log(f"\nSummary: 0 placed, {len(cumulative)} skipped, 0 error(s).")
        emit(event="job_end", success=0, skipped=len(cumulative), failures=0,
             stopped=False)
        return True
    try:
        discs = discover_discs(cfg, scfg, max_discs=max_discs, only_discs=only_discs)
    except PlanningError as exc:
        log(f"ERROR while discovering discs: {exc}")
        return False
    if not discs:
        log("ERROR: no disc folders found.")
        return False
    pre_skipped: dict[int, list[tuple[int, int]]] = {}
    if not is_auto:
        for idx, disc in enumerate(discs):
            if disc.start < 1 or disc.end < disc.start or disc.end > len(cumulative):
                continue
            expected = cumulative[disc.start - 1:disc.end]
            if expected and all_episodes_complete(dest_index, expected):
                pre_skipped[idx] = expected
    auto_state = None
    dest_durations: dict[Path, float] = {}
    metadata_runtimes: dict[tuple[int, int], float] = {}
    if is_auto:
        try:
            auto_state = prepare_auto_state(
                discs, dest_index, match_by_duration=scfg.match_by_duration)
        except PlanningError as exc:
            log(f"ERROR: {exc}")
            return False
        if dest_index.files:
            log("Reading existing Plex durations for duration matching (cached)...")
            for f in dest_index.files:
                try:
                    dur_s = ffprobe_duration_cached(cache, ffprobe, f.path)
                    if dur_s > 0:
                        dest_durations[f.path] = dur_s
                except Exception:  # noqa: BLE001
                    pass
        if scfg.metadata_mapping:
            metadata_runtimes = fetch_episode_runtimes(cfg, scfg.show)
            if metadata_runtimes:
                log(f"Loaded metadata runtimes for {len(metadata_runtimes)} episode(s).")
            else:
                log("No metadata episode runtimes available; using duration heuristics.")
    emit(event="job_start", total_episodes=len(cumulative), discs=len(discs),
         show=scfg.show, mode="dry_run" if dry_run else "run")
    if dry_run:
        log(f"--- DRY-RUN: {len(discs)} disc(s), nothing will be encoded or changed ---")
    else:
        log(f"--- RUN: {len(discs)} disc(s), {len(cumulative)} episodes in total ---")

    failures = 0
    success = 0
    skipped = 0
    all_ok = True
    stopped = False

    if dry_run:
        auto_aborted_dry: set = set()
        for i, disc in enumerate(discs):
            if _wait_while_paused(should_pause, should_stop):
                break
            if is_auto and disc.season in auto_aborted_dry:
                log(f"\nDisc {disc.label}: skipped (earlier error in this season).")
                continue
            if i in pre_skipped:
                n = len(pre_skipped[i])
                log(f"\nDisc {disc.label}: skipped ({n} episode(s) already present as MKV).")
                continue
            log(f"\nDisc {disc.label}  ({disc.source.name})")
            try:
                scan_log = (cfg.paths.log_dir / _safe(scfg.show) / "_dryrun"
                            / f"{_safe(disc.label)}.scan.log")
                titles, _ = scan_titles_cached(cache, hb, disc.source,
                                               log_path=scan_log)
                if is_auto:
                    tasks = plan_auto_disc_tasks(
                        disc, titles, dest_index, auto_state, backup_show_root,
                        scfg, show_dir, dest_durations=dest_durations,
                        match_by_duration=scfg.match_by_duration,
                        metadata_runtimes=metadata_runtimes)
                    if not tasks:
                        log("  (no episode titles on this disc - bonus/extra disc, skipping)")
                else:
                    tasks = plan_disc_tasks(disc, titles, dest_index, cumulative,
                                            backup_show_root, scfg, show_dir)
                tasks = apply_overrides(
                    tasks, disc.label, scfg.source_folder, overrides,
                    dest_index, backup_show_root, scfg, show_dir)
            except Exception as exc:  # noqa: BLE001
                log(f"  ERROR: {exc}")
                failures += 1
                all_ok = False
                if is_auto:
                    auto_aborted_dry.add(disc.season)
                continue
            for task in tasks:
                settings = make_settings(task.title, cfg.encoding, cfg.audio,
                                         cfg.subtitles)
                for line in describe_task(task, settings):
                    log(line)
        if is_auto:
            remaining = auto_remaining(
                {k: v for k, v in auto_state.items() if k not in auto_aborted_dry})
            if remaining:
                log(f"ERROR: auto mapping incomplete: {remaining} destination "
                    f"episode/file(s) were not covered by the source discs.")
                failures += 1
                all_ok = False
        log(f"\nDry-run complete. Errors: {failures}")
        emit(event="job_end", success=0, skipped=0, failures=failures,
             stopped=False)
        return all_ok

    work_root = cfg.paths.work_dir / "work" / _safe(scfg.show)
    copy_workers = max(1, int(cfg.encoding.max_parallel_copies))
    copy_pool = ThreadPoolExecutor(max_workers=copy_workers)
    copy_futures: dict[int, object] = {}

    def submit_copy(i: int) -> None:
        while i < len(discs) and i in pre_skipped:
            i += 1
        if i < len(discs) and i not in copy_futures:
            d = discs[i]
            copy_futures[i] = copy_pool.submit(atomic_copy, d.source, d.local_copy)

    def prefetch_from(i: int) -> None:
        for j in range(i, min(len(discs), i + copy_workers + 1)):
            submit_copy(j)

    prefetch_from(0)
    auto_aborted: set = set()
    try:
        for i, disc in enumerate(discs):
            if _wait_while_paused(should_pause, should_stop):
                stopped = True
                log("Stop requested while paused; run stopped before the next disc starts.")
                break
            if should_stop is not None and should_stop():
                stopped = True
                log("Stop requested; run stopped before the next disc starts.")
                break
            if i in pre_skipped:
                expected = pre_skipped[i]
                log(f"\nDisc {disc.label}: skipped ({len(expected)} episode(s) "
                    f"already present as MKV).")
                skipped += len(expected)
                emit(event="episode", status="skip",
                     target=f"{len(expected)} episode(s) already present",
                     label=disc.label, units=len(expected))
                emit(event="disc_done", label=disc.label, ok=True)
                continue
            if i not in copy_futures:
                submit_copy(i)
            if is_auto and disc.season in auto_aborted:
                fut = copy_futures.get(i)
                if fut is not None:
                    try:
                        fut.result()
                    except Exception:  # noqa: BLE001
                        pass
                permanent_delete(disc.local_copy.parent)
                prefetch_from(i + 1)
                log(f"\nDisc {disc.label}: skipped (earlier error in this season).")
                continue
            fut = copy_futures.get(i)
            if fut is None:
                continue
            try:
                fut.result()
            except Exception as exc:  # noqa: BLE001
                log(f"\n[ERROR] copying {disc.label} failed: {exc}")
                state.record_failure(disc.source, 0, disc.local_copy, str(exc))
                permanent_delete(disc.local_copy.parent)
                failures += 1
                all_ok = False
                if is_auto:
                    auto_aborted.add(disc.season)
                prefetch_from(i + 1)
                continue
            prefetch_from(i + 1)
            log(f"\n=== Disc {disc.label} ready on local disk "
                f"({disc.local_copy}) ===")
            emit(event="disc_start", label=disc.label, index=i + 1,
                 count=len(discs))
            scan_log = (cfg.paths.log_dir / _safe(scfg.show) / _safe(disc.label)
                        / "scan.log")
            try:
                titles, _ = scan_titles_cached(cache, hb, disc.local_copy,
                                               log_path=scan_log)
                if is_auto:
                    tasks = plan_auto_disc_tasks(
                        disc, titles, dest_index, auto_state, backup_show_root,
                        scfg, show_dir, dest_durations=dest_durations,
                        match_by_duration=scfg.match_by_duration,
                        metadata_runtimes=metadata_runtimes)
                    if not tasks:
                        log("  (no episode titles on this disc - bonus/extra disc, skipping)")
                else:
                    tasks = plan_disc_tasks(disc, titles, dest_index, cumulative,
                                            backup_show_root, scfg, show_dir)
                tasks = apply_overrides(
                    tasks, disc.label, scfg.source_folder, overrides,
                    dest_index, backup_show_root, scfg, show_dir)
            except Exception as exc:  # noqa: BLE001
                log(f"[ERROR] planning {disc.label}: {exc}")
                state.record_failure(disc.local_copy, 0, disc.label, str(exc))
                permanent_delete(disc.local_copy.parent)
                failures += 1
                all_ok = False
                if is_auto:
                    auto_aborted.add(disc.season)
                continue

            pending: list[EpisodeTask] = []
            for task in tasks:
                if state.is_done(task.target) and task.target.exists():
                    log(f"  [SKIP] {task.target.name} already done according to state.")
                    skipped += 1
                    emit(event="episode", status="skip", target=task.target.name,
                         label=disc.label, units=task.ep_end - task.ep_start + 1)
                    continue
                if task.action == "skip_existing" or task.target.exists():
                    log(f"  [SKIP] {task.target.name} already exists in Plex.")
                    try:
                        state.mark_done(disc.source, int(task.title.get("Index", 0)),
                                        task.target, task.target.stat().st_size,
                                        task.duration)
                    except OSError:
                        pass
                    skipped += 1
                    emit(event="episode", status="skip", target=task.target.name,
                         label=disc.label, units=task.ep_end - task.ep_start + 1)
                    continue
                pending.append(task)

            if pending and _wait_while_paused(should_pause, should_stop):
                stopped = True
                log("Stop requested while paused; run stopped before new episodes are encoded.")
                break
            if pending and should_stop is not None and should_stop():
                stopped = True
                log("Stop requested; run stopped before new episodes are encoded.")
                break

            disc_error = False
            if pending:
                out_dir = work_root / _safe(disc.label) / "out"
                log_dir = cfg.paths.log_dir / _safe(scfg.show) / _safe(disc.label)
                workers = max(1, min(cfg.encoding.max_parallel_encodes, len(pending)))
                log(f"  encoding {len(pending)} episode(s) with {workers} worker(s)...")
                results: dict[int, EncodeResult] = {}
                with ThreadPoolExecutor(max_workers=workers) as enc_pool:
                    fmap = {
                        enc_pool.submit(_encode_one, cfg, hb, ffprobe, disc, task,
                                        out_dir, log_dir): task
                        for task in pending
                    }
                    for f in as_completed(fmap):
                        task = fmap[f]
                        try:
                            res = f.result()
                        except Exception as exc:  # noqa: BLE001
                            res = EncodeResult(task, make_settings(
                                task.title, cfg.encoding, cfg.audio, cfg.subtitles),
                                out_dir / task.target.name,
                                log_dir / (task.target.stem + ".log"), False,
                                0.0, [f"unexpected error: {exc}"])
                        results[id(task)] = res
                        log(f"    [{'OK' if res.ok else 'FAIL'}] encoding "
                            f"{task.target.name} ({res.elapsed:.0f}s)"
                            + (f" - {'; '.join(res.errors)}" if res.errors else ""))

                for task in pending:
                    res = results[id(task)]
                    if not res.ok:
                        log(f"  [FAIL] {task.target.name}: {'; '.join(res.errors)}"
                            f" (log: {res.log_path})")
                        state.record_failure(disc.local_copy,
                                             int(task.title.get("Index", 0)),
                                             task.target, "; ".join(res.errors))
                        failures += 1
                        disc_error = True
                        all_ok = False
                        emit(event="episode", status="fail", target=task.target.name,
                             label=disc.label, units=task.ep_end - task.ep_start + 1,
                             error="; ".join(res.errors), log=str(res.log_path))
                        continue
                    try:
                        for old_path, backup_path in zip(
                                task.old_paths,
                                task.backup_paths + [None] * len(task.old_paths)):
                            if old_path.exists():
                                if backup_path is not None:
                                    atomic_copy(old_path, backup_path)
                                    verify_size(backup_path,
                                                old_path.stat().st_size)
                        local_size = res.out_path.stat().st_size
                        atomic_copy(res.out_path, task.target)
                        verify_size(task.target, local_size)
                        remote_errors = verify_output(
                            ffprobe, task.target, task.duration,
                            res.settings.video_codec_family,
                            len(res.settings.audio_outputs),
                            len(res.settings.subtitle_tracks),
                            tolerance_sec=cfg.encoding.duration_tolerance_seconds,
                            expected_chapters=res.settings.chapters)
                        if remote_errors:
                            raise RuntimeError("remote verification: "
                                               + "; ".join(remote_errors))
                        for old_path in task.old_paths:
                            if old_path.exists():
                                old_path.unlink()
                        state.mark_done(disc.source,
                                        int(task.title.get("Index", 0)),
                                        task.target,
                                        task.target.stat().st_size, task.duration)
                        try:
                            res.out_path.unlink()
                        except OSError:
                            pass
                        success += 1
                        log(f"  [OK] {task.target.name} placed "
                            f"({local_size / (1024 * 1024):.1f} MB, "
                            f"encode {res.elapsed:.0f}s)"
                            + (f"; old file(s) backed up: "
                               f"{', '.join(p.name for p in task.old_paths)}"
                               if task.backup_paths else ""))
                        emit(event="episode", status="ok", target=task.target.name,
                             label=disc.label, units=task.ep_end - task.ep_start + 1)
                    except Exception as exc:  # noqa: BLE001
                        log(f"  [FAIL] processing {task.target.name}: {exc}"
                            f" (log: {res.log_path})")
                        state.record_failure(disc.local_copy,
                                             int(task.title.get("Index", 0)),
                                             task.target, str(exc))
                        failures += 1
                        disc_error = True
                        all_ok = False
                        emit(event="episode", status="fail", target=task.target.name,
                             label=disc.label, units=task.ep_end - task.ep_start + 1,
                             error=str(exc), log=str(res.log_path))

            freed = permanent_delete(work_root / _safe(disc.label))
            if freed:
                log(f"  temporary copies permanently deleted ({freed / (1024 * 1024):.1f} MB).")
            if not disc_error:
                log(f"=== Disc {disc.label} finished ===")
            else:
                log(f"=== Disc {disc.label} finished with errors ===")
            emit(event="disc_done", label=disc.label, ok=not disc_error)
    finally:
        copy_pool.shutdown(wait=True)
        permanent_delete(work_root)

    if is_auto:
        remaining = auto_remaining(
            {k: v for k, v in auto_state.items() if k not in auto_aborted})
        if remaining:
            log(f"ERROR: auto mapping incomplete: {remaining} destination "
                f"episode/file(s) were not covered by the source discs.")
            failures += 1
            all_ok = False

    if (all_ok and not stopped and cfg.delete_backups_on_success
            and float(cfg.encoding.keep_backups_hours) <= 0):
        freed = permanent_delete(backup_show_root)
        if freed:
            log(f"Backups permanently deleted after successful job "
                f"({freed / (1024 * 1024):.1f} MB freed).")

    log(f"\nSummary: {success} placed, {skipped} skipped, "
        f"{failures} error(s)." + (" (stopped on request)" if stopped else ""))
    emit(event="job_end", success=success, skipped=skipped, failures=failures,
         stopped=stopped)
    return all_ok and not stopped


# ---------------------------------------------------------------------------
# Separate files per disc folder (strategy = 'files_cumulative')
# ---------------------------------------------------------------------------

def _discover_file_discs(cfg: Config, scfg: SeriesConfig,
                         max_discs: int | None = None,
                         only_discs: set[int] | None = None) -> list[dict]:
    src_dir = cfg.paths.source_root / scfg.source_folder
    if not src_dir.exists():
        raise PlanningError(f"Source folder does not exist: {src_dir}")
    discs: list[dict] = []
    for d in sorted(src_dir.iterdir(), key=lambda x: _natkey(x.name)):
        if not d.is_dir():
            continue
        m = DISC_RE.search(d.name)
        if not m:
            continue
        if any(lbl and lbl in d.name.lower() for lbl in scfg.skip_disc_labels):
            continue
        num, start, end = int(m.group(1)), int(m.group(2)), int(m.group(3))
        files = sorted(
            [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in FILE_EXTS],
            key=lambda p: _natkey(p.name))
        if not files:
            raise PlanningError(f"Disc folder '{d}' contains no video files.")
        discs.append({"number": num, "folder": d, "label": d.name,
                      "start": start, "end": end, "files": files})
    discs.sort(key=lambda x: x["number"])
    if only_discs:
        discs = [d for d in discs if d["number"] in only_discs]
    if max_discs is not None:
        discs = discs[:max_discs]
    return discs


def _cumulative_for_series(scfg: SeriesConfig,
                           dest_index: DestShowIndex) -> list[tuple[int, int]]:
    if scfg.season_lengths:
        out: list[tuple[int, int]] = []
        for season, length in enumerate(scfg.season_lengths, start=1):
            for ep in range(1, length + 1):
                out.append((season, ep))
        return out
    return build_cumulative(dest_index.season_max)


def _plan_files_disc(disc: dict, hb: str, ffprobe: str,
                     cumulative: list[tuple[int, int]], scfg: SeriesConfig,
                     show_dir: Path, log_dir: Path,
                     cache: MediaCache | None = None) -> list[EpisodeTask]:
    """Scan separate files, filter out play-all/extras and map them to episodes."""
    min_s = scfg.min_episode_minutes * 60.0
    max_s = scfg.max_episode_minutes * 60.0
    candidates: list[tuple[Path, dict, float]] = []
    for p in disc["files"]:
        try:
            dur = ffprobe_duration_cached(cache, ffprobe, p)
        except Exception:  # noqa: BLE001
            dur = 0.0
        if dur < min_s or dur > max_s:
            continue
        scan_log = log_dir / f"{_safe(p.stem)}.scan.log"
        titles, _ = scan_titles_cached(cache, hb, p, log_path=scan_log)
        if not titles:
            continue
        title = titles[0]
        hb_dur = duration_seconds(title)
        if hb_dur < min_s or hb_dur > max_s:
            continue
        candidates.append((p, title, hb_dur))
    expected = disc["end"] - disc["start"] + 1
    if len(candidates) != expected:
        raise PlanningError(
            f"Disc {disc['label']}: found {len(candidates)} episode files "
            f"({', '.join(c[0].name for c in candidates)}), expected {expected}.")
    tasks: list[EpisodeTask] = []
    for offset, (path, title, dur) in enumerate(candidates):
        cum = disc["start"] - 1 + offset
        if cum >= len(cumulative):
            raise PlanningError(f"Disc {disc['label']}: range falls outside the episode list.")
        season, ep = cumulative[cum]
        season_dir = show_dir / f"Season {season:02d}"
        target = season_dir / f"{scfg.show} - S{season:02d}E{ep:02d}.mkv"
        action = "skip_existing" if target.exists() else "encode"
        tasks.append(EpisodeTask(title=title, duration=dur, season=season,
                                 ep_start=ep, ep_end=ep, target=target,
                                 old_paths=[], backup_paths=[],
                                 action=action, source_path=path))
    return tasks


def run_files_series(cfg: Config, scfg: SeriesConfig, *, dry_run: bool,
                     hb: str, ffprobe: str, state: StateStore,
                     log=print, max_discs: int | None = None,
                     progress: ProgressCB = None,
                     should_stop: StopCB = None,
                     should_pause: PauseCB = None,
                     only_discs: set[int] | None = None,
                     cache: MediaCache | None = None) -> bool:
    report_events: list[dict] = []

    def emit(**kw) -> None:
        report_events.append(dict(kw))
        if kw.get("event") == "job_end":
            try:
                write_job_reports(cfg, scfg.show, dry_run, report_events, log)
            except Exception:  # noqa: BLE001
                pass
        if progress is not None:
            try:
                progress(kw)
            except Exception:  # noqa: BLE001
                pass

    show_dir = destination_root(cfg, scfg) / scfg.show
    backup_show_root = cfg.paths.backup_dir / destination_label(scfg) / scfg.show
    dest_index = scan_dest_show(show_dir)
    overrides = load_overrides(cfg)
    cumulative = _cumulative_for_series(scfg, dest_index)
    if not cumulative:
        log(f"ERROR: no episode layout known for {scfg.show}.")
        return False
    if all_episodes_complete(dest_index, cumulative):
        emit(event="job_start", total_episodes=len(cumulative), discs=0,
             show=scfg.show, mode="dry_run" if dry_run else "run")
        log(f"Show '{scfg.show}': all {len(cumulative)} episode(s) already present "
            f"as MKV; skipping show without copying or scanning discs.")
        emit(event="episode", status="skip",
             target=f"all {len(cumulative)} episode(s) already complete",
             label="", units=len(cumulative))
        log(f"\nSummary: 0 placed, {len(cumulative)} skipped, 0 error(s).")
        emit(event="job_end", success=0, skipped=len(cumulative), failures=0,
             stopped=False)
        return True
    try:
        if scfg.strategy == "files_boxset":
            src_dir = cfg.paths.source_root / scfg.source_folder
            if not src_dir.exists():
                raise PlanningError(f"Source folder does not exist: {src_dir}")
            files = sorted(
                [p for p in src_dir.rglob("*") if p.is_file()
                 and p.suffix.lower() in FILE_EXTS
                 and not (p.name.startswith(".") or p.name.startswith("#"))],
                key=lambda p: _natkey(str(p.relative_to(src_dir))))
            discs = [{"number": 1, "folder": src_dir, "label": scfg.source_folder,
                      "start": 1, "end": len(cumulative), "files": files}] if files else []
        else:
            discs = _discover_file_discs(cfg, scfg, max_discs=max_discs, only_discs=only_discs)
    except PlanningError as exc:
        log(f"ERROR while discovering discs: {exc}")
        return False
    if not discs:
        log("ERROR: no disc folders found.")
        return False
    pre_skipped: dict[int, list[tuple[int, int]]] = {}
    for idx, disc in enumerate(discs):
        start, end = disc["start"], disc["end"]
        if start < 1 or end < start or end > len(cumulative):
            continue
        expected = cumulative[start - 1:end]
        if expected and all_episodes_complete(dest_index, expected):
            pre_skipped[idx] = expected
    log(f"Show '{scfg.show}': {len(cumulative)} episodes expected, "
        f"{len(discs)} disc folder(s) found.")
    emit(event="job_start", total_episodes=len(cumulative), discs=len(discs),
         show=scfg.show, mode="dry_run" if dry_run else "run")
    log(("--- DRY-RUN ---" if dry_run else
         f"--- RUN: {len(discs)} disc(s), {len(cumulative)} episodes in total ---"))

    failures = 0
    success = 0
    skipped = 0
    all_ok = True
    stopped = False
    work_root = cfg.paths.work_dir / "work" / _safe(scfg.show)

    if dry_run:
        for i, disc in enumerate(discs):
            if _wait_while_paused(should_pause, should_stop):
                break
            if i in pre_skipped:
                n = len(pre_skipped[i])
                log(f"\nDisc {disc['label']}: skipped ({n} episode(s) already present as MKV).")
                continue
            log(f"\nDisc {disc['label']}  (range {disc['start']}-{disc['end']})")
            try:
                log_dir = (cfg.paths.log_dir / _safe(scfg.show) / "_dryrun"
                           / _safe(disc["label"]))
                tasks = _plan_files_disc(disc, hb, ffprobe, cumulative, scfg,
                                         show_dir, log_dir, cache=cache)
                tasks = apply_overrides(
                    tasks, disc["label"], scfg.source_folder, overrides,
                    dest_index, backup_show_root, scfg, show_dir)
            except Exception as exc:  # noqa: BLE001
                log(f"  ERROR: {exc}")
                failures += 1
                all_ok = False
                continue
            for task in tasks:
                settings = make_settings(task.title, cfg.encoding, cfg.audio,
                                         cfg.subtitles)
                for line in describe_task(task, settings):
                    log(line)
        log(f"\nDry-run complete. Errors: {failures}")
        emit(event="job_end", success=0, skipped=0, failures=failures,
             stopped=False)
        return all_ok

    for i, disc in enumerate(discs):
        if _wait_while_paused(should_pause, should_stop):
            stopped = True
            log("Stop requested while paused; run stopped before the next disc starts.")
            break
        if should_stop is not None and should_stop():
            stopped = True
            log("Stop requested; run stopped before the next disc starts.")
            break
        if i in pre_skipped:
            expected = pre_skipped[i]
            log(f"\nDisc {disc['label']}: skipped ({len(expected)} episode(s) "
                f"already present as MKV).")
            skipped += len(expected)
            emit(event="episode", status="skip",
                 target=f"{len(expected)} episode(s) already present",
                 label=disc["label"], units=len(expected))
            continue
        log(f"\n=== Disc {disc['label']} ===")
        emit(event="disc_start", label=disc["label"], index=i + 1,
             count=len(discs))
        log_dir = cfg.paths.log_dir / _safe(scfg.show) / _safe(disc["label"])
        try:
            tasks = _plan_files_disc(disc, hb, ffprobe, cumulative, scfg,
                                     show_dir, log_dir, cache=cache)
            tasks = apply_overrides(
                tasks, disc["label"], scfg.source_folder, overrides,
                dest_index, backup_show_root, scfg, show_dir)
        except Exception as exc:  # noqa: BLE001
            log(f"[ERROR] planning {disc['label']}: {exc}")
            state.record_failure(disc["folder"], 0, disc["label"], str(exc))
            permanent_delete(work_root / _safe(disc["label"]))
            failures += 1
            all_ok = False
            continue

        pending: list[EpisodeTask] = []
        for task in tasks:
            if state.is_done(task.target) and task.target.exists():
                log(f"  [SKIP] {task.target.name} already done according to state.")
                skipped += 1
                emit(event="episode", status="skip", target=task.target.name,
                     label=disc["label"], units=task.ep_end - task.ep_start + 1)
                continue
            if task.action == "skip_existing" or task.target.exists():
                log(f"  [SKIP] {task.target.name} already exists in Plex.")
                try:
                    state.mark_done(task.source_path or disc["folder"],
                                    int(task.title.get("Index", 1)), task.target,
                                    task.target.stat().st_size, task.duration)
                except OSError:
                    pass
                skipped += 1
                emit(event="episode", status="skip", target=task.target.name,
                     label=disc["label"], units=task.ep_end - task.ep_start + 1)
                continue
            pending.append(task)

        if pending and _wait_while_paused(should_pause, should_stop):
            stopped = True
            log("Stop requested while paused; run stopped before new episodes are encoded.")
            break
        if pending and should_stop is not None and should_stop():
            stopped = True
            log("Stop requested; run stopped before new episodes are encoded.")
            break

        disc_error = False
        if pending:
            out_dir = work_root / _safe(disc["label"]) / "out"
            src_dir = work_root / _safe(disc["label"]) / "src"
            workers = max(1, min(cfg.encoding.max_parallel_encodes, len(pending)))
            log(f"  encoding {len(pending)} episode(s) with {workers} worker(s)...")
            results: dict[int, EncodeResult] = {}
            with ThreadPoolExecutor(max_workers=workers) as enc_pool:
                fmap = {}
                for task in pending:
                    local_src = src_dir / task.source_path.name  # type: ignore[union-attr]
                    fmap[enc_pool.submit(
                        _encode_file_one, cfg, hb, ffprobe, task, local_src,
                        out_dir, log_dir)] = task
                for f in as_completed(fmap):
                    task = fmap[f]
                    try:
                        res = f.result()
                    except Exception as exc:  # noqa: BLE001
                        res = EncodeResult(task, make_settings(
                            task.title, cfg.encoding, cfg.audio, cfg.subtitles),
                            out_dir / task.target.name,
                            log_dir / (task.target.stem + ".log"), False,
                            0.0, [f"unexpected error: {exc}"])
                    results[id(task)] = res
                    log(f"    [{'OK' if res.ok else 'FAIL'}] encoding "
                        f"{task.target.name} ({res.elapsed:.0f}s)"
                        + (f" - {'; '.join(res.errors)}" if res.errors else ""))

            for task in pending:
                res = results[id(task)]
                if not res.ok:
                    log(f"  [FAIL] {task.target.name}: {'; '.join(res.errors)}"
                        f" (log: {res.log_path})")
                    state.record_failure(task.source_path or disc["folder"],
                                         int(task.title.get("Index", 1)),
                                         task.target, "; ".join(res.errors))
                    failures += 1
                    disc_error = True
                    all_ok = False
                    emit(event="episode", status="fail", target=task.target.name,
                         label=disc["label"], units=task.ep_end - task.ep_start + 1,
                         error="; ".join(res.errors), log=str(res.log_path))
                    continue
                try:
                    local_size = res.out_path.stat().st_size
                    atomic_copy(res.out_path, task.target)
                    verify_size(task.target, local_size)
                    remote_errors = verify_output(
                        ffprobe, task.target, task.duration,
                        res.settings.video_codec_family,
                        len(res.settings.audio_outputs),
                        len(res.settings.subtitle_tracks),
                        tolerance_sec=cfg.encoding.duration_tolerance_seconds,
                        expected_chapters=res.settings.chapters)
                    if remote_errors:
                        raise RuntimeError("remote verification: "
                                           + "; ".join(remote_errors))
                    state.mark_done(task.source_path or disc["folder"],
                                    int(task.title.get("Index", 1)), task.target,
                                    task.target.stat().st_size, task.duration)
                    for p in (res.out_path, res.local_src):
                        try:
                            if p is not None and p.exists():
                                p.unlink()
                        except OSError:
                            pass
                    success += 1
                    log(f"  [OK] {task.target.name} placed "
                        f"({local_size / (1024 * 1024):.1f} MB, "
                        f"encode {res.elapsed:.0f}s)")
                    emit(event="episode", status="ok", target=task.target.name,
                         label=disc["label"], units=task.ep_end - task.ep_start + 1)
                except Exception as exc:  # noqa: BLE001
                    log(f"  [FAIL] processing {task.target.name}: {exc}"
                        f" (log: {res.log_path})")
                    state.record_failure(task.source_path or disc["folder"],
                                         int(task.title.get("Index", 1)),
                                         task.target, str(exc))
                    failures += 1
                    disc_error = True
                    all_ok = False
                    emit(event="episode", status="fail", target=task.target.name,
                         label=disc["label"], units=task.ep_end - task.ep_start + 1,
                         error=str(exc), log=str(res.log_path))
        freed = permanent_delete(work_root / _safe(disc["label"]))
        if freed:
            log(f"  temporary copies permanently deleted ({freed / (1024 * 1024):.1f} MB).")
        log(f"=== Disc {disc['label']} {'finished' if not disc_error else 'finished with errors'} ===")
        emit(event="disc_done", label=disc["label"], ok=not disc_error)

    permanent_delete(work_root)
    log(f"\nSummary: {success} placed, {skipped} skipped, "
        f"{failures} error(s)." + (" (stopped on request)" if stopped else ""))
    emit(event="job_end", success=success, skipped=skipped, failures=failures,
         stopped=stopped)
    return all_ok and not stopped


def run_job(cfg: Config, scfg: SeriesConfig, *, keep_awake: bool = True,
            **kwargs) -> bool:
    """Run a series job and keep the computer awake while it is working."""
    log = kwargs.get("log", print)
    dry_run = bool(kwargs.get("dry_run", False))
    guard = AwakeGuard(keep_awake and not dry_run)
    cache = kwargs.pop("cache", None)
    own_cache = cache is None
    if own_cache:
        cache = MediaCache(cfg.paths.cache_db)
    kwargs["cache"] = cache
    if guard.start():
        log("Sleep prevention enabled: the computer will stay awake while this job runs.")
    try:
        if scfg.strategy in ("files_cumulative", "files_boxset"):
            return run_files_series(cfg, scfg, **kwargs)
        return run_series(cfg, scfg, **kwargs)
    finally:
        if own_cache and cache is not None:
            cache.close()
        if guard.active:
            guard.stop()
            log("Sleep prevention released.")
