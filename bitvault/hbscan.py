"""HandBrakeCLI --json scan parser."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000 if subprocess.os.name == "nt" else 0


class ScanError(RuntimeError):
    pass


def scan_titles(hb_path: str, source: Path, log_path: Path | None = None,
                timeout: int | None = 900) -> tuple[list[dict], int]:
    """Scan all titles of a source with HandBrakeCLI and return (titles, main feature index)."""
    cmd = [hb_path, "-i", str(source), "-t", "0", "--scan", "--json"]
    proc = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )
    text = proc.stdout or ""
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(" ".join(cmd) + "\n\n" + text, encoding="utf-8")
    idx = text.find("JSON Title Set: {")
    if idx < 0:
        raise ScanError(f"No 'JSON Title Set' found while scanning {source} "
                        f"(exit {proc.returncode})")
    start = text.find("{", idx)
    end = text.find("HandBrake has exited.", start)
    chunk = text[start:end if end > 0 else len(text)].rstrip()
    last = chunk.rfind("}")
    if last < 0:
        raise ScanError(f"Incomplete JSON while scanning {source}")
    try:
        data = json.loads(chunk[:last + 1])
    except json.JSONDecodeError as exc:
        raise ScanError(f"JSON parse error while scanning {source}: {exc}") from exc
    return list(data.get("TitleList", [])), int(data.get("MainFeature", 0) or 0)
