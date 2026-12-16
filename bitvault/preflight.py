"""Configuration validation and preflight checks for paths, tools and encoders."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .lock import LockError, SingleInstanceLock
from .tools import resolve_tool

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


@dataclass
class Check:
    name: str
    status: str  # "ok", "warn", "error"
    detail: str

    def as_dict(self) -> dict:
        return {"name": self.name, "status": self.status, "detail": self.detail}


def _check(name: str, status: str, detail: str) -> Check:
    return Check(name=name, status=status, detail=detail)


def _existing_ancestor(path: Path) -> Path | None:
    p = Path(path)
    try:
        p = p.resolve()
    except OSError:
        pass
    while not p.exists():
        parent = p.parent
        if parent == p:
            return None
        p = parent
    return p if p.exists() else None


def _free_gb(path: Path) -> float | None:
    anchor = _existing_ancestor(path)
    if anchor is None:
        return None
    try:
        return shutil.disk_usage(str(anchor)).free / (1024 ** 3)
    except OSError:
        return None


def _check_readable_dir(name: str, path: Path) -> Check:
    if not path.exists():
        return _check(name, "error", f"Folder does not exist: {path}")
    if not path.is_dir():
        return _check(name, "error", f"Not a folder: {path}")
    try:
        next(iter(path.iterdir()), None)
    except OSError as exc:
        return _check(name, "error", f"Cannot read folder {path}: {exc}")
    return _check(name, "ok", str(path))


def _check_writable_dir(name: str, path: Path, *, test_write: bool,
                        create: bool) -> Check:
    if not path.exists():
        if create and test_write:
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return _check(name, "error", f"Cannot create folder {path}: {exc}")
        else:
            parent = _existing_ancestor(path)
            if parent is None:
                return _check(name, "error", f"Drive/path is not available: {path}")
            if create:
                return _check(name, "warn",
                              f"Folder does not exist yet (will be created): {path}")
            return _check(name, "error", f"Folder does not exist: {path}")
    if not path.is_dir():
        return _check(name, "error", f"Not a folder: {path}")
    if test_write:
        probe = path / f".bitvault_preflight_{os.getpid()}_{uuid.uuid4().hex[:8]}.tmp"
        try:
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError as exc:
            return _check(name, "error", f"Folder is not writable: {path} ({exc})")
        return _check(name, "ok", f"Writable: {path}")
    if os.name != "nt" and not os.access(path, os.W_OK):
        return _check(name, "error", f"Folder is not writable: {path}")
    return _check(name, "ok", f"Exists: {path}")


def _check_space(name: str, path: Path) -> Check:
    free = _free_gb(path)
    if free is None:
        return _check(name, "error", f"Cannot determine free space for {path}")
    if free < 2.0:
        return _check(name, "error", f"Only {free:.1f} GB free on {path}")
    if free < 20.0:
        return _check(name, "warn", f"{free:.1f} GB free on {path} (low)")
    return _check(name, "ok", f"{free:.1f} GB free on {path}")


def _tool_version(tool: str, args: list[str]) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [tool] + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=20,
            creationflags=CREATE_NO_WINDOW)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if proc.returncode != 0 or not lines:
        return False, (lines[-1] if lines else f"exit code {proc.returncode}")
    return True, lines[0]


def _check_tool(name: str, configured: str, fallback_name: str,
                version_args: list[str]) -> tuple[Check, str | None]:
    try:
        resolved = resolve_tool(configured, fallback_name)
    except FileNotFoundError as exc:
        return _check(name, "error", str(exc)), None
    ok, version = _tool_version(resolved, version_args)
    if not ok:
        return _check(name, "error", f"{name} failed to start: {version}"), resolved
    return _check(name, "ok", f"{version} ({resolved})"), resolved


def _check_encoder(name: str, hb: str, encoder: str) -> Check:
    try:
        proc = subprocess.run(
            [hb, "--encoder-preset-list", encoder], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            errors="replace", timeout=25, creationflags=CREATE_NO_WINDOW)
    except Exception as exc:  # noqa: BLE001
        return _check(f"Encoder {encoder}", "error", str(exc))
    out = proc.stdout or ""
    ok = (proc.returncode == 0 and "(null)" not in out
          and f"'{encoder}'" in out and "Available --encoder-preset" in out)
    if ok:
        return _check(f"Encoder {encoder}", "ok", "Available in HandBrakeCLI")
    tail = " ".join(out.strip().splitlines()[-2:])[:200]
    return _check(f"Encoder {encoder}", "warn",
                  f"Could not confirm encoder availability ({tail})")


def run_preflight(cfg: Config, hb: str | None = None,
                  ffprobe: str | None = None, *, test_writes: bool = True,
                  lock_held: bool = False) -> list[Check]:
    checks: list[Check] = []

    # --- Paths -----------------------------------------------------------
    checks.append(_check_readable_dir("Source root readable", cfg.paths.source_root))
    checks.append(_check_writable_dir(
        "Movies destination", cfg.paths.movies_dest, test_write=test_writes,
        create=False))
    checks.append(_check_writable_dir(
        "Series destination", cfg.paths.series_dest, test_write=test_writes,
        create=False))
    checks.append(_check_writable_dir(
        "Documentaries destination", cfg.paths.docs_dest, test_write=test_writes,
        create=False))
    checks.append(_check_writable_dir(
        "Work folder", cfg.paths.work_dir, test_write=test_writes, create=True))
    checks.append(_check_writable_dir(
        "Backup folder", cfg.paths.backup_dir, test_write=test_writes, create=True))
    checks.append(_check_space("Free space work folder", cfg.paths.work_dir))
    checks.append(_check_space("Free space backup folder", cfg.paths.backup_dir))

    # --- Tools -----------------------------------------------------------
    if hb is None:
        tool_check, resolved_hb = _check_tool(
            "HandBrakeCLI", cfg.tools.handbrakecli, "HandBrakeCLI.exe",
            ["--version"])
        checks.append(tool_check)
        hb = resolved_hb
    else:
        ok, version = _tool_version(hb, ["--version"])
        checks.append(_check("HandBrakeCLI", "ok" if ok else "error",
                             version if ok else f"Failed to start: {version}"))
    if ffprobe is None:
        tool_check, _ = _check_tool(
            "ffprobe", cfg.tools.ffprobe, "ffprobe.exe", ["-version"])
        checks.append(tool_check)
    else:
        ok, version = _tool_version(ffprobe, ["-version"])
        checks.append(_check("ffprobe", "ok" if ok else "error",
                             version if ok else f"Failed to start: {version}"))

    # --- Encoders --------------------------------------------------------
    if hb:
        if not cfg.encoding.encoders:
            checks.append(_check("Encoders", "error",
                                 "No encoders configured in [encoding]."))
        for enc in cfg.encoding.encoders:
            checks.append(_check_encoder("Encoder check", hb, enc))
    else:
        checks.append(_check("Encoders", "error",
                             "Skipped: HandBrakeCLI not available."))

    # --- Single instance lock -------------------------------------------
    if lock_held:
        checks.append(_check("Single-instance lock", "ok",
                             "This BitVault instance holds the library lock."))
    else:
        lock = SingleInstanceLock(cfg.base_dir / "bitvault.lock")
        try:
            lock.acquire()
        except LockError:
            checks.append(_check("Single-instance lock", "error",
                                 "Another BitVault instance is already using this library."))
        else:
            lock.release()
            checks.append(_check("Single-instance lock", "ok",
                                 "No other BitVault instance is running."))
    return checks
