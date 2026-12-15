"""Run HandBrakeCLI with logging."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000 if subprocess.os.name == "nt" else 0


def run_encode(hb_path: str, args: list[str], log_path: Path,
               cwd: Path | None = None) -> tuple[int, float]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    with log_path.open("w", encoding="utf-8", errors="replace") as log:
        log.write(" ".join(args) + "\n\n")
        log.flush()
        proc = subprocess.run(args, stdout=log, stderr=subprocess.STDOUT,
                              cwd=str(cwd) if cwd else None,
                              creationflags=CREATE_NO_WINDOW)
    return proc.returncode, time.monotonic() - start
