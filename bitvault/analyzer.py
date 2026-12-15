"""Choose video, audio and subtitle settings based on a HandBrake scan."""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from .config import AudioConfig, EncodingConfig, SubtitlesConfig

AUDIO_COPY_MAP = {
    "ac3": "copy:ac3",
    "eac3": "copy:eac3",
    "truehd": "copy:truehd",
    "aac": "copy:aac",
    "mp3": "copy:mp3",
    "mp2": "copy:mp2",
    "opus": "copy:opus",
    "vorbis": "copy:vorbis",
    "flac": "copy:flac",
    "alac": "copy:alac",
    "pcm": "copy:pcm",
}


@dataclass
class AudioOutput:
    input_track: int
    encoder: str
    bitrate: int
    mixdown: str
    name: str


@dataclass
class EncodeSettings:
    encoder: str
    preset: str
    quality: float
    resolution_class: str
    audio_outputs: list[AudioOutput] = field(default_factory=list)
    subtitle_tracks: list[int] = field(default_factory=list)
    chapters: int = 0
    video_codec_family: str = "hevc"


def duration_seconds(title: dict) -> float:
    d = title.get("Duration") or {}
    return (float(d.get("Hours", 0)) * 3600 + float(d.get("Minutes", 0)) * 60
            + float(d.get("Seconds", 0))
            + float(d.get("Milliseconds", 0)) / 1000.0)


def resolution_class(height: int) -> str:
    if height <= 576:
        return "sd"
    if height <= 720:
        return "hd720"
    if height <= 1080:
        return "hd1080"
    return "uhd4k"


def choose_video(title: dict, enc: EncodingConfig) -> tuple[str, str, float, str]:
    enc_name = enc.encoders[0]
    preset = enc.preset_nvenc if "nvenc" in enc_name else (
        enc.preset_x265 if "x265" in enc_name else "medium")
    geom = title.get("Geometry") or {}
    height = int(geom.get("Height", 0) or 0)
    rclass = resolution_class(height)
    quality = float(enc.quality.get(rclass, enc.quality.get("sd", 22.0)))
    return enc_name, preset, quality, rclass


def _is_commentary(track: dict) -> bool:
    attrs = track.get("Attributes") or {}
    if attrs.get("Commentary") or attrs.get("AltCommentary"):
        return True
    name = (track.get("Name") or "").lower()
    desc = (track.get("Description") or "").lower()
    return "commentary" in name or "commentary" in desc


def is_commentary_title(title: dict) -> bool:
    auds = title.get("AudioList") or []
    return bool(auds) and all(_is_commentary(a) for a in auds)


def _channel_label(track: dict) -> str:
    layout = str(track.get("ChannelLayout") or "").split("(")[0].strip()
    ch = int(track.get("ChannelCount") or 0)
    if layout in ("stereo", "2.0") or ch == 2:
        return "Stereo"
    if layout in ("mono", "1.0") or ch == 1:
        return "Mono"
    if layout:
        return layout
    return f"{ch}ch"


LANG_NAMES = {
    "eng": "English", "nld": "Dutch", "dut": "Dutch", "spa": "Spanish",
    "fra": "French", "fre": "French", "deu": "German", "ger": "German",
    "ita": "Italian", "por": "Portuguese", "dan": "Danish", "fin": "Finnish",
    "nor": "Norwegian", "swe": "Swedish", "jpn": "Japanese", "kor": "Korean",
    "zho": "Chinese", "chi": "Chinese", "ara": "Arabic", "rus": "Russian",
    "pol": "Polish", "tur": "Turkish", "und": "Unknown",
}


def _language_name(track: dict) -> str:
    code = str(track.get("LanguageCode") or "").lower()
    if code in LANG_NAMES:
        return LANG_NAMES[code]
    name = str(track.get("Language") or "").replace("\ufffd", "").strip()
    return name or code or "Unknown"


def _passthrough_encoder(track: dict, allowed: list[str]) -> str | None:
    cn = str(track.get("CodecName") or "").lower()
    desc = str(track.get("Description") or "").upper()
    if cn == "dca":
        if "DTS-HD" in desc or "DTS:X" in desc:
            return "copy:dtshd" if "dtshd" in allowed else None
        return "copy:dts" if "dts" in allowed else None
    enc = AUDIO_COPY_MAP.get(cn)
    if enc is None:
        return None
    key = cn if cn not in ("truehd",) else "truehd"
    if key not in allowed:
        return None
    return enc


def choose_audio(title: dict, cfg: AudioConfig) -> list[AudioOutput]:
    outputs: list[AudioOutput] = []
    for idx, track in enumerate(title.get("AudioList") or [], start=1):
        tnum = int(track.get("TrackNumber") or idx)
        ch = int(track.get("ChannelCount") or 2)
        lang = _language_name(track)
        label = _channel_label(track)
        src_bitrate = int(track.get("BitRate") or 0)
        base_name = f"{lang} {label}"
        copy_enc = _passthrough_encoder(track, cfg.passthrough_codecs)
        if copy_enc:
            # HandBrake ignores -B and -6 for copy tracks; still pass a sensible value
            br = round(src_bitrate / 1000) if src_bitrate >= 1000 else 384
            mix = "5point1" if ch > 2 else ("mono" if ch == 1 else "stereo")
            outputs.append(AudioOutput(tnum, copy_enc, br, mix, base_name))
        else:
            if ch > 2:
                mix = "7point1" if ch > 6 else "5point1"
                outputs.append(AudioOutput(tnum, cfg.surround_codec,
                                           cfg.surround_bitrate, mix, base_name))
            elif ch == 1:
                outputs.append(AudioOutput(tnum, cfg.stereo_codec,
                                           cfg.mono_bitrate, "mono", base_name))
            else:
                outputs.append(AudioOutput(tnum, cfg.stereo_codec,
                                           cfg.stereo_fallback_bitrate, "stereo",
                                           base_name))
        if cfg.add_stereo_aac and ch > 2:
            outputs.append(AudioOutput(tnum, "av_aac", cfg.stereo_bitrate,
                                       "stereo", f"{lang} Stereo"))
    return outputs


def choose_subtitles(title: dict, cfg: SubtitlesConfig) -> list[int]:
    subs = title.get("SubtitleList") or []
    if not cfg.keep_all_embedded:
        return []
    tracks: list[int] = []
    for idx, sub in enumerate(subs, start=1):
        tnum = int(sub.get("TrackNumber") or idx)
        tracks.append(tnum)
    return tracks


def make_settings(title: dict, enc: EncodingConfig, audio: AudioConfig,
                  subs: SubtitlesConfig) -> EncodeSettings:
    encoder, preset, quality, rclass = choose_video(title, enc)
    audio_outputs = choose_audio(title, audio)
    subtitle_tracks = choose_subtitles(title, subs)
    chapters = len(title.get("ChapterList") or [])
    return EncodeSettings(encoder=encoder, preset=preset, quality=quality,
                          resolution_class=rclass, audio_outputs=audio_outputs,
                          subtitle_tracks=subtitle_tracks, chapters=chapters)


def build_encode_args(hb_path: str, source: str | Path, title_index: int,
                      output: str | Path, settings: EncodeSettings,
                      enc: EncodingConfig,
                      external_srts: list[tuple[str, str]] | None = None,
                      srt_codeset: str = "UTF-8") -> list[str]:
    args: list[str] = [
        hb_path, "-i", str(source), "-t", str(title_index), "-o", str(output),
        "-f", enc.container, "-e", settings.encoder, "-q", f"{settings.quality:g}",
        "--encoder-preset", settings.preset,
    ]
    if enc.decomb:
        args.append("--decomb")
    args.append("--auto-anamorphic")
    if settings.chapters:
        args.append("-m")

    if settings.audio_outputs:
        args += [
            "-a", ",".join(str(a.input_track) for a in settings.audio_outputs),
            "-E", ",".join(a.encoder for a in settings.audio_outputs),
            "-B", ",".join(str(a.bitrate) for a in settings.audio_outputs),
            "-6", ",".join(a.mixdown for a in settings.audio_outputs),
            "-A", ",".join(a.name for a in settings.audio_outputs),
        ]
    else:
        args += ["-a", "none"]

    if settings.subtitle_tracks:
        args += ["-s", ",".join(str(t) for t in settings.subtitle_tracks)]
    else:
        args += ["-s", "none"]

    if external_srts:
        files = ",".join(f for f, _ in external_srts)
        langs = ",".join(l for _, l in external_srts)
        args += ["--srt-file", files, "--srt-lang", langs,
                 "--srt-codeset", ",".join([srt_codeset] * len(external_srts))]
    return args
