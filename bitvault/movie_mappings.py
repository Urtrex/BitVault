"""Local manual mappings for movie sources to Plex video files (or ignore)."""

from __future__ import annotations

import json
from pathlib import Path

from .config import Config

MOVIE_MAPPINGS_FILENAME = "movie_mappings.json"


def normalize_entry_id(entry_id: str) -> str:
    return str(entry_id).replace("\\", "/").strip("/")


def movie_mappings_path(cfg: Config) -> Path:
    return cfg.base_dir / MOVIE_MAPPINGS_FILENAME


def load_movie_mappings(cfg: Config) -> dict[str, dict]:
    path = movie_mappings_path(cfg)
    try:
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        result: dict[str, dict] = {}
        for key, value in data.items():
            nk = normalize_entry_id(key)
            if not nk:
                continue
            if isinstance(value, str):
                text = value.strip()
                if text.lower() in ("ignore", "skip", "bonus"):
                    result[nk] = {"mode": "ignore"}
                elif text:
                    result[nk] = {"mode": "replace",
                                  "plex_file": text.replace("\\", "/")}
            elif isinstance(value, dict):
                result[nk] = dict(value)
        return result
    except Exception:  # noqa: BLE001
        return {}


def save_movie_mappings(cfg: Config, mappings: dict) -> None:
    path = movie_mappings_path(cfg)
    path.write_text(json.dumps(mappings, indent=2, ensure_ascii=False),
                    encoding="utf-8")


def set_movie_mapping(cfg: Config, entry_id: str, mode: str,
                      plex_file: str | None = None) -> dict:
    mappings = load_movie_mappings(cfg)
    key = normalize_entry_id(entry_id)
    if not key:
        raise ValueError("entry_id is required")
    mode = str(mode).strip().lower()
    if mode in ("ignore", "skip", "bonus"):
        mappings[key] = {"mode": "ignore"}
    elif mode in ("replace", "file"):
        if not plex_file:
            raise ValueError("plex_file is required")
        mappings[key] = {"mode": "replace",
                         "plex_file": str(plex_file).replace("\\", "/")}
    else:
        raise ValueError(f"Unknown movie mapping mode: {mode}")
    save_movie_mappings(cfg, mappings)
    return mappings


def get_movie_mapping(mappings: dict, entry_id: str) -> dict | None:
    key = normalize_entry_id(entry_id)
    if key in mappings:
        return mappings[key]
    low = key.casefold()
    for existing_key, value in mappings.items():
        if normalize_entry_id(existing_key).casefold() == low:
            return value
    return None
