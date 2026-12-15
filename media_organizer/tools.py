"""Helpers for locating and checking external CLI tools."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def _winget_search(exe_name: str) -> Path | None:
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    if not base.exists():
        return None
    for match in base.rglob(exe_name):
        if match.is_file():
            return match
    return None


def resolve_tool(configured: str, fallback_name: str) -> str:
    """Return a usable path/name for a CLI tool."""
    p = Path(configured)
    if p.is_file():
        return str(p)
    # configured may also be just an executable name
    found = shutil.which(configured)
    if found:
        return found
    found = shutil.which(fallback_name)
    if found:
        return found
    w = _winget_search(fallback_name)
    if w:
        return str(w)
    raise FileNotFoundError(
        f"Tool '{fallback_name}' not found (config: '{configured}'). "
        "Install HandBrakeCLI/FFmpeg or set the correct path in config.toml."
    )


def run_version(tool: str, args: list[str] | None = None) -> str:
    cmd = [tool] + (args or ["--version"])
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8", errors="replace")
    return proc.stdout.strip()


def check_tools(hb: str, ffprobe: str) -> None:
    for tool, label in ((hb, "HandBrakeCLI"), (ffprobe, "ffprobe")):
        if not Path(tool).is_file() and shutil.which(tool) is None:
            raise FileNotFoundError(f"{label} not found: {tool}")
