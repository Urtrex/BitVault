"""ffprobe calls and validation of encoded output files."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000 if subprocess.os.name == "nt" else 0


class VerifyError(RuntimeError):
    pass


def ffprobe_json(ffprobe_path: str, media: str | Path) -> dict:
    cmd = [ffprobe_path, "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", "-show_chapters", str(media)]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding="utf-8", errors="replace",
                          creationflags=CREATE_NO_WINDOW, timeout=180)
    if proc.returncode != 0:
        raise VerifyError(
            f"ffprobe failed for {media}: {proc.stderr.strip()[:500]}")
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise VerifyError(f"Invalid ffprobe JSON for {media}: {exc}") from exc


def verify_output(ffprobe_path: str, media: str | Path,
                  duration_sec: float, expected_video_codec: str,
                  expected_audio: int, expected_subtitles: int,
                  tolerance_sec: float = 3.0,
                  expected_chapters: int = 0) -> list[str]:
    """Check that an output file is complete and usable."""
    errors: list[str] = []
    try:
        info = ffprobe_json(ffprobe_path, media)
    except Exception as exc:  # noqa: BLE001
        return [str(exc)]
    fmt = info.get("format") or {}
    streams = info.get("streams") or []
    try:
        dur = float(fmt.get("duration")) if fmt.get("duration") else 0.0
    except ValueError:
        dur = 0.0
    if dur <= 0:
        errors.append("no valid duration")
    else:
        tol = max(tolerance_sec, dur * 0.005)
        if duration_sec > 0 and abs(dur - duration_sec) > tol:
            errors.append(f"duration mismatch: {dur:.2f}s vs source {duration_sec:.2f}s")
    try:
        if int(fmt.get("size", 0) or 0) <= 0:
            errors.append("file size is 0")
    except ValueError:
        pass

    videos = [s for s in streams if s.get("codec_type") == "video"]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    if not videos:
        errors.append("no video stream")
    else:
        v = videos[0]
        codec = str(v.get("codec_name") or "").lower()
        if expected_video_codec == "hevc" and codec not in ("hevc", "h265"):
            errors.append(f"video codec is {codec}, expected hevc")
        if not v.get("width") or not v.get("height"):
            errors.append("video has no resolution")
    if len(audios) != expected_audio:
        errors.append(f"audio tracks: {len(audios)}, expected {expected_audio}")
    if len(subs) < expected_subtitles:
        errors.append(f"subtitle tracks: {len(subs)}, expected at least {expected_subtitles}")
    # A source with only one (implicit) chapter does not need a chapter list in the MKV;
    # for multiple chapters we do want to see them in the output.
    if expected_chapters > 1:
        chapters = info.get("chapters") or []
        if not chapters:
            errors.append("chapters are missing")
    return errors
