#!/usr/bin/env python3
"""Command line interface for analysing and transcoding the media library.

Examples:
    python transcode.py --config config.toml --only "FRIENDS (series)" --dry-run --max-discs 2
    python transcode.py --config config.toml --only "FRIENDS (series)" --run
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from bitvault.config import load_config
from bitvault.lock import LockError, SingleInstanceLock
from bitvault.maintenance import startup_cleanup
from bitvault.pipeline import run_job
from bitvault.preflight import run_preflight
from bitvault.state import StateStore
from bitvault.tools import check_tools, resolve_tool


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(Path(__file__).with_name("config.toml")))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true",
                      help="Analyse and show a report only; change nothing.")
    mode.add_argument("--run", action="store_true",
                      help="Actually run (encode, upload, replace old Plex files).")
    mode.add_argument("--preflight", action="store_true",
                      help="Check paths, permissions, tools, encoders and lock.")
    parser.add_argument("--only", action="append", default=None,
                        help="Limit to one or more shows from [series] in config.toml "
                             "(use the source folder name, e.g. 'FRIENDS (series)').")
    parser.add_argument("--max-discs", type=int, default=None,
                        help="Process only the first N discs (useful for testing).")
    parser.add_argument("--allow-sleep", action="store_true",
                        help="Allow Windows to sleep while the job runs "
                             "(by default sleep is prevented).")
    parser.add_argument("--discs", default=None,
                        help="Only process these disc numbers for series jobs "
                             "(comma-separated, e.g. 20 or 20,21).")
    args = parser.parse_args(argv)
    only_discs: set[int] | None = None
    if args.discs:
        try:
            only_discs = {int(x.strip()) for x in args.discs.split(",") if x.strip()}
        except ValueError:
            print("ERROR: --discs must be a comma-separated list of disc numbers", file=sys.stderr)
            return 2

    cfg = load_config(args.config)
    lock = SingleInstanceLock(cfg.base_dir / "bitvault.lock")
    try:
        lock.acquire()
    except LockError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    try:
        return _run(args, cfg, only_discs)
    finally:
        lock.release()


def _run(args, cfg, only_discs: set[int] | None) -> int:
    if args.preflight:
        checks = run_preflight(cfg, test_writes=True, lock_held=True)
        errors = 0
        for chk in checks:
            print(f"[{chk.status.upper():5}] {chk.name}: {chk.detail}")
            if chk.status == "error":
                errors += 1
        return 0 if errors == 0 else 1
    try:
        hb = resolve_tool(cfg.tools.handbrakecli, "HandBrakeCLI.exe")
        ffprobe = resolve_tool(cfg.tools.ffprobe, "ffprobe.exe")
        check_tools(hb, ffprobe)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    cfg.paths.log_dir.mkdir(parents=True, exist_ok=True)
    startup_cleanup(cfg, log=print)
    run_log = cfg.paths.log_dir / ("run_" + datetime.now().strftime("%Y%m%d_%H%M%S")
                                   + ("_dryrun" if args.dry_run else "") + ".log")

    def log(msg: str) -> None:
        line = f"{datetime.now():%H:%M:%S} {msg}"
        print(line, flush=True)
        with run_log.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(line + "\n")

    log(f"Config: {Path(args.config).resolve()}")
    log(f"HandBrakeCLI: {hb}")
    log(f"ffprobe: {ffprobe}")
    log(f"Mode: {'DRY-RUN' if args.dry_run else 'RUN'}  log: {run_log}")

    keys = args.only if args.only else list(cfg.series.keys())
    unknown = [k for k in keys if k not in cfg.series]
    if unknown:
        log(f"ERROR: unknown show(s) {unknown}. Known: {list(cfg.series.keys())}")
        return 2

    state = StateStore(cfg.paths.state_db)
    all_ok = True
    try:
        for key in keys:
            scfg = cfg.series[key]
            log(f"\n########## {key} -> {scfg.show} ##########")
            ok = run_job(cfg, scfg, dry_run=args.dry_run, hb=hb,
                         ffprobe=ffprobe, state=state, log=log,
                         max_discs=args.max_discs,
                         only_discs=only_discs,
                         keep_awake=not args.allow_sleep)
            all_ok = all_ok and ok
    finally:
        state.close()
    log(f"\nFinished. Result: {'OK' if all_ok else 'WITH ERRORS'}  (log: {run_log})")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
