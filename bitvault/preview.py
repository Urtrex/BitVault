"""Build a structured mapping preview (dry-run) for a series, with overrides."""

from __future__ import annotations

from pathlib import Path

from .cache import MediaCache, ffprobe_duration_cached, scan_titles_cached
from .config import Config, SeriesConfig
from .metadata import fetch_episode_runtimes
from .overrides import apply_overrides, load_overrides, task_override_key
from .series import (
    DestShowIndex, EpisodeTask, PlanningError, all_episodes_complete,
    auto_remaining, auto_show_complete, build_cumulative, destination_label,
    destination_root, discover_discs, plan_auto_disc_tasks, plan_disc_tasks,
    prepare_auto_state, scan_dest_show,
)


def _safe(name: str) -> str:
    import re
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()


def _task_row(disc_label: str, task: EpisodeTask,
              overrides: dict, show_key: str) -> dict:
    key = task_override_key(task)
    value = ((overrides.get(show_key) or {}).get(disc_label) or {}).get(key)
    notes: list[str] = []
    if value:
        notes.append(f"manual override: {value}")
    if task.action == "skip_existing":
        notes.append("target already exists")
    elif task.old_paths:
        notes.append("replaces " + ", ".join(p.name for p in task.old_paths))
    else:
        notes.append("new episode")
    return {
        "disc": disc_label,
        "key": key,
        "duration": task.duration,
        "season": task.season,
        "ep_start": task.ep_start,
        "ep_end": task.ep_end,
        "target": str(task.target),
        "action": task.action,
        "old_paths": [str(p) for p in task.old_paths],
        "note": "; ".join(notes),
    }


def _note_row(disc_label: str, note: str) -> dict:
    return {
        "disc": disc_label, "key": None, "duration": 0.0, "season": 0,
        "ep_start": 0, "ep_end": 0, "target": "", "action": "note",
        "old_paths": [], "note": note,
    }


def build_series_preview(cfg: Config, scfg: SeriesConfig, hb: str,
                         ffprobe: str, cache: MediaCache | None = None) -> dict:
    """Return {"message": str, "rows": [...]} without modifying any media."""
    own_cache = cache is None
    if own_cache:
        cache = MediaCache(cfg.paths.cache_db)
    try:
        return _build(cfg, scfg, hb, ffprobe, cache)
    finally:
        if own_cache and cache is not None:
            cache.close()


def _build(cfg: Config, scfg: SeriesConfig, hb: str, ffprobe: str,
           cache: MediaCache) -> dict:
    from .pipeline import (
        _cumulative_for_series, _discover_file_discs, _plan_files_disc,
    )

    show_dir = destination_root(cfg, scfg) / scfg.show
    backup_show_root = cfg.paths.backup_dir / destination_label(scfg) / scfg.show
    dest_index = scan_dest_show(show_dir)
    overrides = load_overrides(cfg)
    show_key = scfg.source_folder
    rows: list[dict] = []
    is_auto = scfg.strategy == "disc_auto"

    if scfg.strategy in ("files_cumulative", "files_boxset"):
        cumulative = _cumulative_for_series(scfg, dest_index)
        if not cumulative:
            return {"message": f"No episode layout known for {scfg.show}.", "rows": []}
        if all_episodes_complete(dest_index, cumulative):
            return {"message": f"All {len(cumulative)} episode(s) already present "
                               f"as MKV; nothing to map.", "rows": []}
        if scfg.strategy == "files_boxset":
            src_dir = cfg.paths.source_root / scfg.source_folder
            from .pipeline import FILE_EXTS, _natkey, _safe
            files = sorted(
                [p for p in src_dir.rglob("*") if p.is_file()
                 and p.suffix.lower() in FILE_EXTS],
                key=lambda p: _natkey(str(p.relative_to(src_dir))))
            discs = [{"number": 1, "folder": src_dir, "label": scfg.source_folder,
                      "start": 1, "end": len(cumulative), "files": files}]
        else:
            discs = _discover_file_discs(cfg, scfg)
        for disc in discs:
            label = disc["label"]
            log_dir = cfg.paths.log_dir / _safe(scfg.show) / "_preview" / _safe(label)
            try:
                tasks = _plan_files_disc(disc, hb, ffprobe, cumulative, scfg,
                                         show_dir, log_dir, cache=cache)
            except Exception as exc:  # noqa: BLE001
                rows.append(_note_row(label, f"ERROR: {exc}"))
                continue
            tasks = apply_overrides(tasks, label, show_key, overrides,
                                    dest_index, backup_show_root, scfg, show_dir)
            if not tasks:
                rows.append(_note_row(label, "No episode titles planned."))
            for task in tasks:
                rows.append(_task_row(label, task, overrides, show_key))
        return {"message": f"{len(discs)} disc folder(s) previewed.", "rows": rows}

    if dest_index.season_max:
        cumulative = build_cumulative(dest_index.season_max)
    elif scfg.season_lengths:
        cumulative = []
        for s_idx, length in enumerate(scfg.season_lengths, start=1):
            for ep in range(1, length + 1):
                cumulative.append((s_idx, ep))
    else:
        return {"message": f"No existing episodes found for {scfg.show} "
                           f"and no season_lengths configured.", "rows": []}
    if is_auto and scfg.match_by_duration:
        complete = auto_show_complete(dest_index)
    else:
        complete = all_episodes_complete(dest_index, cumulative)
    if complete:
        return {"message": f"All {len(cumulative)} episode(s) already present as "
                           f"MKV; nothing to map.", "rows": []}

    discs = discover_discs(cfg, scfg)
    auto_state = None
    dest_durations: dict[Path, float] = {}
    metadata_runtimes: dict[tuple[int, int], float] = {}
    if is_auto:
        auto_state = prepare_auto_state(discs, dest_index,
                                        match_by_duration=scfg.match_by_duration)
        for f in dest_index.files:
            try:
                dur_s = ffprobe_duration_cached(cache, ffprobe, f.path)
                if dur_s > 0:
                    dest_durations[f.path] = dur_s
            except Exception:  # noqa: BLE001
                pass
        if scfg.metadata_mapping:
            metadata_runtimes = fetch_episode_runtimes(cfg, scfg.show)

    aborted: set = set()
    for disc in discs:
        label = disc.label
        if is_auto and disc.season in aborted:
            rows.append(_note_row(label, "Skipped after an earlier error in this season."))
            continue
        try:
            titles, _ = scan_titles_cached(
                cache, hb, disc.source,
                log_path=cfg.paths.log_dir / _safe(scfg.show) / "_preview"
                / f"{_safe(label)}.scan.log")
            if is_auto:
                tasks = plan_auto_disc_tasks(
                    disc, titles, dest_index, auto_state, backup_show_root,
                    scfg, show_dir, dest_durations=dest_durations,
                    match_by_duration=scfg.match_by_duration,
                    metadata_runtimes=metadata_runtimes)
            else:
                tasks = plan_disc_tasks(disc, titles, dest_index, cumulative,
                                        backup_show_root, scfg, show_dir)
        except Exception as exc:  # noqa: BLE001
            rows.append(_note_row(label, f"ERROR: {exc}"))
            if is_auto:
                aborted.add(disc.season)
            continue
        tasks = apply_overrides(tasks, label, show_key, overrides,
                                dest_index, backup_show_root, scfg, show_dir)
        if not tasks:
            rows.append(_note_row(label, "No episode titles planned "
                                         "(bonus/extra disc or all titles overridden)."))
        for task in tasks:
            rows.append(_task_row(label, task, overrides, show_key))

    if is_auto and auto_state is not None:
        remaining = auto_remaining(
            {k: v for k, v in auto_state.items() if k not in aborted})
        if remaining:
            rows.append(_note_row("", f"Mapping incomplete: {remaining} destination "
                                      f"episode/file(s) not covered by source discs."))
    return {"message": f"{len(discs)} disc(s) previewed.", "rows": rows}
