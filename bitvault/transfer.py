"""File transfers with verification (local copy, upload, backup)."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

CHUNK = 8 * 1024 * 1024


class TransferError(RuntimeError):
    pass


def _copy_chunked(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as fin, dst.open("wb") as fout:
        while True:
            buf = fin.read(CHUNK)
            if not buf:
                break
            fout.write(buf)


def atomic_copy(src: Path, dst: Path, retries: int = 3) -> int:
    """Copy src to dst through a .part file and verify the size."""
    src = Path(src)
    dst = Path(dst)
    if not src.exists():
        raise TransferError(f"Source does not exist: {src}")
    src_size = src.stat().st_size
    if dst.exists() and dst.stat().st_size == src_size:
        return src_size
    part = dst.with_name(dst.name + ".part")
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            if part.exists():
                part.unlink()
            _copy_chunked(src, part)
            if part.stat().st_size != src_size:
                raise TransferError(
                    f"Size mismatch after copy: {part.stat().st_size} != {src_size}")
            os.replace(part, dst)
            if dst.stat().st_size != src_size:
                raise TransferError("Size mismatch after rename")
            return src_size
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            if attempt < retries:
                time.sleep(2 * attempt)
    raise TransferError(f"Copy failed after {retries} attempts: {src} -> {dst}: {last_err}")


def verify_size(path: Path, expected: int) -> None:
    if not path.exists():
        raise TransferError(f"File does not exist: {path}")
    size = path.stat().st_size
    if size != expected:
        raise TransferError(f"Size mismatch: {path} ({size} != {expected})")


def permanent_delete(path: str | Path) -> int:
    """Permanently delete a file or folder (bypasses the Windows Recycle Bin).

    Returns the number of bytes removed. Missing paths are ignored.
    """
    p = Path(path)
    if not p.exists():
        return 0
    try:
        if p.is_dir():
            freed = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            shutil.rmtree(p)
            return freed
        size = p.stat().st_size
        p.unlink()
        return size
    except OSError:
        return 0
