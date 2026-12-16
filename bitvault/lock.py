"""Single-instance process lock shared by the GUI and CLI."""

from __future__ import annotations

import os
from pathlib import Path


class LockError(RuntimeError):
    pass


class SingleInstanceLock:
    """Advisory OS file lock; released automatically when the process exits."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.fh = None
        self.acquired = False

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        mode = "r+b" if self.path.exists() else "w+b"
        fh = self.path.open(mode)
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b" ")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise LockError(
                        f"Another BitVault instance is already using this library "
                        f"(lock: {self.path}).") from exc
            else:
                import fcntl
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise LockError(
                        f"Another BitVault instance is already using this library "
                        f"(lock: {self.path}).") from exc
            fh.seek(0)
            fh.truncate()
            fh.write(f"pid={os.getpid()}\n".encode("ascii"))
            fh.flush()
            self.fh = fh
            self.acquired = True
        except Exception:
            try:
                fh.close()
            except OSError:
                pass
            raise

    def release(self) -> None:
        if not self.acquired or self.fh is None:
            return
        try:
            self.fh.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                try:
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            try:
                self.fh.close()
            except OSError:
                pass
            self.fh = None
            self.acquired = False

    def __enter__(self) -> "SingleInstanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
