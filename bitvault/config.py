"""Load and validate configuration (TOML, standard library only)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class PathsConfig:
    source_root: Path
    movies_dest: Path
    series_dest: Path
    docs_dest: Path
    work_dir: Path
    backup_dir: Path
    state_db: Path
    log_dir: Path


@dataclass
class ToolsConfig:
    handbrakecli: str
    ffprobe: str


@dataclass
class EncodingConfig:
    encoders: list[str]
    preset_nvenc: str
    preset_x265: str
    quality: dict[str, float]
    decomb: bool
    container: str
    max_parallel_encodes: int
    duration_tolerance_seconds: float


@dataclass
class AudioConfig:
    passthrough_codecs: list[str]
    add_stereo_aac: bool
    stereo_bitrate: int
    surround_codec: str
    surround_bitrate: int
    stereo_codec: str
    stereo_fallback_bitrate: int
    mono_bitrate: int


@dataclass
class SubtitlesConfig:
    keep_all_embedded: bool
    include_external_subs: bool
    srt_codeset: str


@dataclass
class SeriesConfig:
    source_folder: str
    show: str
    strategy: str
    min_episode_minutes: float = 15.0
    max_episode_minutes: float = 65.0
    skip_disc_labels: list[str] = field(default_factory=lambda: ["Bonus"])
    backup_existing: bool = True
    prefer_surround_audio: bool = False
    season_lengths: list[int] = field(default_factory=list)


@dataclass
class Config:
    base_dir: Path
    paths: PathsConfig
    tools: ToolsConfig
    encoding: EncodingConfig
    audio: AudioConfig
    subtitles: SubtitlesConfig
    series: dict[str, SeriesConfig]
    ignore_source_folders: list[str] = field(default_factory=list)
    delete_backups_on_success: bool = True


def _p(value: Any) -> Path:
    return Path(str(value))


def load_config(path: str | Path) -> Config:
    cfg_path = Path(path).resolve()
    with cfg_path.open("rb") as fh:
        raw = tomllib.load(fh)
    base = cfg_path.parent

    p = raw["paths"]
    paths = PathsConfig(
        source_root=_p(p["source_root"]),
        movies_dest=_p(p["movies_dest"]),
        series_dest=_p(p["series_dest"]),
        docs_dest=_p(p["docs_dest"]),
        work_dir=_p(p["work_dir"]),
        backup_dir=_p(p["backup_dir"]),
        state_db=_p(p.get("state_db", "state.db")),
        log_dir=_p(p.get("log_dir", "logs")),
    )
    if not paths.state_db.is_absolute():
        paths.state_db = base / paths.state_db
    if not paths.log_dir.is_absolute():
        paths.log_dir = base / paths.log_dir

    t = raw["tools"]
    tools = ToolsConfig(handbrakecli=str(t["handbrakecli"]),
                        ffprobe=str(t["ffprobe"]))

    e = raw["encoding"]
    encoding = EncodingConfig(
        encoders=list(e.get("encoders", ["nvenc_h265_10bit"])),
        preset_nvenc=str(e.get("preset_nvenc", "slow")),
        preset_x265=str(e.get("preset_x265", "medium")),
        quality={str(k): float(v) for k, v in e.get("quality", {}).items()},
        decomb=bool(e.get("decomb", True)),
        container=str(e.get("container", "av_mkv")),
        max_parallel_encodes=int(e.get("max_parallel_encodes", 1)),
        duration_tolerance_seconds=float(e.get("duration_tolerance_seconds", 3.0)),
    )
    if not encoding.quality:
        encoding.quality = {"sd": 22.0, "hd720": 22.0, "hd1080": 21.0,
                            "uhd4k": 23.0}

    a = raw.get("audio", {})
    audio = AudioConfig(
        passthrough_codecs=[str(x).lower() for x in a.get(
            "passthrough_codecs",
            ["truehd", "eac3", "ac3", "dts", "dtshd", "flac", "alac", "aac",
             "opus", "vorbis", "mp3", "mp2"])],
        add_stereo_aac=bool(a.get("add_stereo_aac", True)),
        stereo_bitrate=int(a.get("stereo_bitrate", 192)),
        surround_codec=str(a.get("surround_codec", "ac3")),
        surround_bitrate=int(a.get("surround_bitrate", 640)),
        stereo_codec=str(a.get("stereo_codec", "av_aac")),
        stereo_fallback_bitrate=int(a.get("stereo_fallback_bitrate", 192)),
        mono_bitrate=int(a.get("mono_bitrate", 128)),
    )

    s = raw.get("subtitles", {})
    subtitles = SubtitlesConfig(
        keep_all_embedded=bool(s.get("keep_all_embedded", True)),
        include_external_subs=bool(s.get("include_external_subs", True)),
        srt_codeset=str(s.get("srt_codeset", "UTF-8")),
    )

    series: dict[str, SeriesConfig] = {}
    for key, val in raw.get("series", {}).items():
        series[key] = SeriesConfig(
            source_folder=key,
            show=str(val["show"]),
            strategy=str(val.get("strategy", "disc_cumulative")),
            min_episode_minutes=float(val.get("min_episode_minutes", 15.0)),
            max_episode_minutes=float(val.get("max_episode_minutes", 65.0)),
            skip_disc_labels=[str(x).lower() for x in val.get(
                "skip_disc_labels", ["Bonus"])],
            backup_existing=bool(val.get("backup_existing", True)),
            prefer_surround_audio=bool(val.get("prefer_surround_audio", False)),
            season_lengths=[int(x) for x in val.get("season_lengths", [])],
        )

    ignore_folders = [str(x) for x in raw.get("movies", {}).get(
        "ignore_source_folders", [])]
    safety = raw.get("safety", {})
    delete_backups = bool(safety.get("delete_backups_on_success", True))
    return Config(base_dir=base, paths=paths, tools=tools, encoding=encoding,
                  audio=audio, subtitles=subtitles, series=series,
                  ignore_source_folders=ignore_folders,
                  delete_backups_on_success=delete_backups)
