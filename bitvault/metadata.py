"""Online metadata lookups: TMDB for movies/TV, TVmaze as a keyless TV fallback."""

from __future__ import annotations

import difflib
import html
import json
import os
import re
import sqlite3
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config

TMDB_BASE = "https://api.themoviedb.org/3"
TVMAZE_BASE = "https://api.tvmaze.com"
USER_AGENT = "BitVault/0.2 (+https://github.com/Urtrex/BitVault)"
CACHE_TTL_SECONDS = 30 * 24 * 3600
DISC_RE = re.compile(r"Dis[ck]\s+(\d+)\s*\((\d+)\s*-\s*(\d+)\)", re.I)


class MetadataError(RuntimeError):
    pass


class MetadataKeyMissing(MetadataError):
    pass


@dataclass
class TitleCandidate:
    provider: str          # "tmdb" or "tvmaze"
    kind: str              # "movie" or "tv"
    id: int
    title: str
    original_title: str = ""
    year: int | None = None
    overview: str = ""
    popularity: float = 0.0
    seasons: list[tuple[int, int]] = field(default_factory=list)
    episodes: list[dict] = field(default_factory=list)
    score: float = 0.0

    @property
    def display_name(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def sanitize_title_for_path(title: str) -> str:
    """Make a title safe for Windows folder/file names."""
    text = (title or "").strip()
    text = text.replace(":", " - ")
    text = re.sub(r'[<>"/\\|?*]', "", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip(". ")
    return text or "Untitled"


def extract_year(text: str) -> int | None:
    m = re.search(r"\((\d{4})\)", text or "")
    if not m:
        m = re.search(r"\b(19\d{2}|20\d{2})\b", text or "")
    if not m:
        return None
    year = int(m.group(1))
    return year if 1900 <= year <= 2099 else None


def clean_title_query(name: str) -> str:
    """Turn a folder/file name into a clean search query."""
    text = re.sub(r"[\._]+", " ", name or "")
    text = re.sub(r"\(\s*(series|serie|complete|19\d{2}|20\d{2})\s*\)", " ", text, flags=re.I)
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(
        r"\b(1080p|720p|2160p|4k|bluray|blu-ray|brrip|webrip|web-dl|webdl|"
        r"x264|x265|hevc|h264|h265|aac|ac3|dts|remux|proper|repack)\b",
        " ", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip(" -_")
    return text or name.strip()


def _save_secrets_file(secrets_file: Path, key: str) -> None:
    data: dict = {}
    try:
        if secrets_file.exists():
            data = json.loads(secrets_file.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        data = {}
    data["tmdb_api_key"] = (key or "").strip()
    secrets_file.parent.mkdir(parents=True, exist_ok=True)
    secrets_file.write_text(json.dumps(data, indent=2), encoding="utf-8")


def save_tmdb_api_key(secrets_file: Path, key: str) -> None:
    value = (key or "").strip()
    from . import secrets as _secrets
    stored = _secrets.save_secret("TMDB_API_KEY", value)
    # Keep an existing local secrets.json in sync (it may still hold the key
    # for backwards compatibility); for new installations only Credential
    # Manager is used when available.
    if not stored or secrets_file.exists():
        _save_secrets_file(secrets_file, value)


def tmdb_key_source(cfg: Config) -> str:
    env = os.environ.get("BITVAULT_TMDB_API_KEY")
    if env and env.strip():
        return "environment variable"
    from . import secrets as _secrets
    if _secrets.load_secret("TMDB_API_KEY"):
        return "Windows Credential Manager"
    secrets_file = cfg.metadata.secrets_file
    try:
        if secrets_file.exists():
            key = str(json.loads(secrets_file.read_text(encoding="utf-8")).get("tmdb_api_key") or "")
            if key.strip():
                return "secrets.json"
    except Exception:  # noqa: BLE001
        pass
    if (cfg.metadata.tmdb_api_key or "").strip():
        return "config.toml / metadata config"
    return "not configured"


def load_tmdb_api_key(cfg: Config) -> str:
    env = os.environ.get("BITVAULT_TMDB_API_KEY")
    if env and env.strip():
        return env.strip()
    from . import secrets as _secrets
    cred_key = _secrets.load_secret("TMDB_API_KEY")
    if cred_key:
        return cred_key
    secrets_file = cfg.metadata.secrets_file
    try:
        if secrets_file.exists():
            key = str(json.loads(secrets_file.read_text(encoding="utf-8")).get("tmdb_api_key") or "")
            if key.strip():
                return key.strip()
    except Exception:  # noqa: BLE001
        pass
    return (cfg.metadata.tmdb_api_key or "").strip()


def _clean_query_with_year(name: str) -> tuple[str, int | None]:
    year = extract_year(name)
    query = clean_title_query(re.sub(r"\(\d{4}\)", " ", name))
    return query, year


def query_from_name(name: str) -> tuple[str, int | None]:
    """Return a clean search title and optional year hint from a folder/file name."""
    return _clean_query_with_year(name)


def test_tmdb_key(cfg: Config, key: str) -> tuple[bool, str]:
    """Check a TMDB API key (v3) or Read Access Token (v4) with a live request."""
    key = (key or "").strip()
    if not key:
        return False, "Please enter a TMDB API Key (v3) or Read Access Token (v4)."
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    url = f"{TMDB_BASE}/configuration"
    if key.count(".") == 2 or len(key) > 60:
        headers["Authorization"] = f"Bearer {key}"
    else:
        url += "?" + urllib.parse.urlencode({"api_key": key})
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(
                req, timeout=min(float(cfg.metadata.timeout_seconds), 15.0)) as resp:
            json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return False, ("TMDB rejected the key (HTTP 401). Check that you copied the "
                           "complete API Key (v3) or Read Access Token (v4).")
        if exc.code == 429:
            return False, "TMDB rate limit reached (HTTP 429). Try again in a moment."
        return False, f"TMDB returned HTTP {exc.code} {exc.reason}."
    except urllib.error.URLError as exc:
        return False, f"Could not reach TMDB to test the key: {exc.reason}"
    except Exception as exc:  # noqa: BLE001
        return False, f"Testing the key failed: {exc}"
    return True, "TMDB key verified successfully."


def _score(query: str, year_hint: int | None, cand: TitleCandidate) -> float:
    nq = normalize(query)
    titles = [normalize(cand.title), normalize(cand.original_title)]
    titles = [t for t in titles if t]
    best = max((difflib.SequenceMatcher(None, nq, t).ratio() for t in titles), default=0.0)
    if any(nq in t or t in nq for t in titles):
        best = max(best, 0.86)
    if year_hint and cand.year:
        if cand.year == year_hint:
            best += 0.08
        elif abs(cand.year - year_hint) > 1:
            best -= 0.05
    return round(best, 4)


def _rank(query: str, year_hint: int | None,
          candidates: list[TitleCandidate]) -> list[TitleCandidate]:
    for c in candidates:
        c.score = _score(query, year_hint, c)
    # merge duplicate titles from the same provider
    seen: set[tuple] = set()
    unique: list[TitleCandidate] = []
    for c in sorted(candidates, key=lambda x: (x.score, x.popularity), reverse=True):
        key = (c.provider, c.kind, c.id)
        if key in seen:
            continue
        seen.add(key)
        unique.append(c)
    return unique


def _strip_html(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()


class MetadataClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.mcfg = cfg.metadata
        self.cache_path = self.mcfg.cache_file
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.cache_path), timeout=30)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, data TEXT, fetched_at REAL)")
        self.conn.commit()

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------- cache/HTTP
    def _cache_get(self, key: str):
        cur = self.conn.execute("SELECT data, fetched_at FROM cache WHERE key = ?", (key,))
        row = cur.fetchone()
        if not row:
            return None
        data, fetched = row
        if time.time() - float(fetched) > CACHE_TTL_SECONDS:
            return None
        try:
            return json.loads(data)
        except Exception:  # noqa: BLE001
            return None

    def _cache_set(self, key: str, value) -> None:
        try:
            self.conn.execute(
                "INSERT OR REPLACE INTO cache(key, data, fetched_at) VALUES (?,?,?)",
                (key, json.dumps(value), time.time()))
            self.conn.commit()
        except Exception:  # noqa: BLE001
            pass

    def _request_json(self, cache_key: str, url: str, headers: dict | None = None):
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, headers=hdrs)
        data = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=self.mcfg.timeout_seconds) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    data = json.loads(raw)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 401:
                    raise MetadataError(
                        "TMDB rejected the API key (HTTP 401). Check the key under 'API keys & help'.") from exc
                if exc.code == 404:
                    raise MetadataError("Metadata not found (HTTP 404).") from exc
                if exc.code == 429:
                    if attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    raise MetadataError(
                        "Metadata API rate limit reached (HTTP 429). Try again later.") from exc
                if exc.code >= 500 and attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise MetadataError(f"Metadata API error: HTTP {exc.code} {exc.reason}") from exc
            except urllib.error.URLError as exc:
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise MetadataError(f"Could not reach metadata API: {exc.reason}") from exc
            except Exception as exc:  # noqa: BLE001
                raise MetadataError(f"Metadata request failed: {exc}") from exc
        self._cache_set(cache_key, data)
        return data

    # ------------------------------------------------------------------ TMDB
    def tmdb_key(self) -> str:
        return load_tmdb_api_key(self.cfg)

    def _tmdb_get(self, path: str, params: dict) -> dict:
        key = self.tmdb_key()
        if not key:
            raise MetadataKeyMissing(
                "No TMDB API key is configured. Open 'API keys & help' in BitVault "
                "to add a free TMDB key (needed for movie lookups).")
        params = dict(params)
        params.setdefault("language", self.mcfg.language)
        key_clean = key.strip()
        headers: dict[str, str] = {}
        if key_clean.count(".") == 2 or len(key_clean) > 60:
            headers["Authorization"] = f"Bearer {key_clean}"
        else:
            params["api_key"] = key_clean
        query = urllib.parse.urlencode(sorted(params.items()))
        url = f"{TMDB_BASE}{path}?{query}"
        # cache key deliberately excludes the API key
        cache_key = f"tmdb:{self.mcfg.language}:{path}:" + urllib.parse.urlencode(
            sorted((k, v) for k, v in params.items() if k != "api_key"))
        return self._request_json(cache_key, url, headers)

    def search_movie(self, query: str, year: int | None = None) -> list[TitleCandidate]:
        query = clean_title_query(query)
        params = {"query": query, "include_adult": "false"}
        if year:
            params["year"] = str(year)
        data = self._tmdb_get("/search/movie", params)
        results = data.get("results") or []
        if not results and year:
            params.pop("year", None)
            data = self._tmdb_get("/search/movie", params)
            results = data.get("results") or []
        cands: list[TitleCandidate] = []
        for r in results:
            rel = str(r.get("release_date") or "")
            yr = int(rel[:4]) if len(rel) >= 4 and rel[:4].isdigit() else None
            cands.append(TitleCandidate(
                provider="tmdb", kind="movie", id=int(r.get("id") or 0),
                title=str(r.get("title") or r.get("original_title") or ""),
                original_title=str(r.get("original_title") or ""),
                year=yr, overview=str(r.get("overview") or ""),
                popularity=float(r.get("popularity") or 0.0)))
        return _rank(query, year, cands)

    def _tmdb_search_tv(self, query: str, year: int | None = None) -> list[TitleCandidate]:
        query = clean_title_query(query)
        params = {"query": query, "include_adult": "false"}
        if year:
            params["first_air_date_year"] = str(year)
        data = self._tmdb_get("/search/tv", params)
        results = data.get("results") or []
        if not results and year:
            params.pop("first_air_date_year", None)
            data = self._tmdb_get("/search/tv", params)
            results = data.get("results") or []
        cands: list[TitleCandidate] = []
        for r in results:
            first = str(r.get("first_air_date") or "")
            yr = int(first[:4]) if len(first) >= 4 and first[:4].isdigit() else None
            cands.append(TitleCandidate(
                provider="tmdb", kind="tv", id=int(r.get("id") or 0),
                title=str(r.get("name") or r.get("original_name") or ""),
                original_title=str(r.get("original_name") or ""),
                year=yr, overview=str(r.get("overview") or ""),
                popularity=float(r.get("popularity") or 0.0)))
        return _rank(query, year, cands)

    def _tmdb_tv_seasons(self, show_id: int) -> list[tuple[int, int]]:
        data = self._tmdb_get(f"/tv/{show_id}", {})
        seasons: list[tuple[int, int]] = []
        for s in data.get("seasons") or []:
            try:
                num = int(s.get("season_number"))
                count = int(s.get("episode_count") or 0)
            except (TypeError, ValueError):
                continue
            if num >= 1 and count > 0:
                seasons.append((num, count))
        seasons.sort()
        return seasons

    # ---------------------------------------------------------------- TVmaze
    def _tvmaze_search_tv(self, query: str) -> list[TitleCandidate]:
        query = clean_title_query(query)
        url = f"{TVMAZE_BASE}/search/shows?" + urllib.parse.urlencode({"q": query})
        cache_key = f"tvmaze:search:{query.lower()}"
        data = self._request_json(cache_key, url)
        cands: list[TitleCandidate] = []
        for item in data or []:
            show = item.get("show") or {}
            premiered = str(show.get("premiered") or "")
            yr = int(premiered[:4]) if len(premiered) >= 4 and premiered[:4].isdigit() else None
            cands.append(TitleCandidate(
                provider="tvmaze", kind="tv", id=int(show.get("id") or 0),
                title=str(show.get("name") or ""), original_title="",
                year=yr, overview=_strip_html(show.get("summary")),
                popularity=float(item.get("score") or 0.0)))
        return _rank(query, None, cands)

    def _tvmaze_episodes(self, show_id: int) -> list[dict]:
        url = f"{TVMAZE_BASE}/shows/{show_id}/episodes"
        cache_key = f"tvmaze:episodes:{show_id}"
        data = self._request_json(cache_key, url)
        return list(data or [])

    def _tvmaze_tv_seasons(self, show_id: int) -> list[tuple[int, int]]:
        counts: dict[int, int] = {}
        for ep in self._tvmaze_episodes(show_id):
            season = ep.get("season")
            if isinstance(season, int) and season >= 1:
                counts[season] = counts.get(season, 0) + 1
        return sorted(counts.items())

    # ------------------------------------------------------------- public TV
    def search_tv(self, query: str, year: int | None = None) -> list[TitleCandidate]:
        query_clean = clean_title_query(query)
        errors: list[str] = []
        if self.tmdb_key():
            try:
                results = self._tmdb_search_tv(query_clean, year)
                if results:
                    return results
            except MetadataError as exc:
                errors.append(str(exc))
        if self.mcfg.tvmaze_fallback:
            try:
                results = self._tvmaze_search_tv(query_clean)
                # TVmaze has no year search; apply year hint in ranking
                if year:
                    results = _rank(query_clean, year, results)
                if results:
                    return results
            except MetadataError as exc:
                errors.append(str(exc))
        if errors:
            raise MetadataError("; ".join(errors))
        if not self.tmdb_key():
            raise MetadataKeyMissing(
                "No TMDB API key configured and the TVmaze fallback is disabled.")
        return []

    def get_tv_seasons(self, candidate: TitleCandidate) -> list[tuple[int, int]]:
        if candidate.seasons:
            return candidate.seasons
        if candidate.provider == "tmdb":
            seasons = self._tmdb_tv_seasons(candidate.id)
        elif candidate.provider == "tvmaze":
            seasons = self._tvmaze_tv_seasons(candidate.id)
        else:
            seasons = []
        candidate.seasons = seasons
        return seasons

    def get_tv_episodes(self, candidate: TitleCandidate) -> list[dict]:
        """Return normalized episode info: season, episode, title, runtime (seconds)."""
        if candidate.episodes:
            return candidate.episodes
        episodes: list[dict] = []
        if candidate.provider == "tmdb":
            seasons = candidate.seasons or self._tmdb_tv_seasons(candidate.id)
            for season_num, _count in seasons:
                data = self._tmdb_get(
                    f"/tv/{candidate.id}/season/{season_num}", {})
                for ep in data.get("episodes") or []:
                    try:
                        season = int(ep.get("season_number") or season_num)
                        number = int(ep.get("episode_number"))
                    except (TypeError, ValueError):
                        continue
                    rt = ep.get("runtime")
                    runtime = (float(rt) * 60.0
                               if isinstance(rt, (int, float)) and rt > 0 else 0.0)
                    episodes.append({
                        "season": season, "episode": number,
                        "title": str(ep.get("name") or ""),
                        "runtime": runtime,
                    })
        elif candidate.provider == "tvmaze":
            for ep in self._tvmaze_episodes(candidate.id):
                season = ep.get("season")
                number = ep.get("number")
                if not (isinstance(season, int) and isinstance(number, int)
                        and season >= 1):
                    continue
                rt = ep.get("runtime")
                runtime = (float(rt) * 60.0
                           if isinstance(rt, (int, float)) and rt > 0 else 0.0)
                episodes.append({
                    "season": season, "episode": number,
                    "title": str(ep.get("name") or ""),
                    "runtime": runtime,
                })
        episodes.sort(key=lambda e: (e["season"], e["episode"]))
        candidate.episodes = episodes
        return episodes


def fetch_episode_info(cfg: Config, show_name: str) -> dict[tuple[int, int], dict]:
    """Look up episode titles/runtimes for a show, ignoring network/key errors."""
    client = None
    try:
        client = MetadataClient(cfg)
        query, year = query_from_name(show_name)
        candidates = client.search_tv(query, year)
        if not candidates:
            return {}
        best = candidates[0]
        if best.score and best.score < 0.5:
            return {}
        result: dict[tuple[int, int], dict] = {}
        for ep in client.get_tv_episodes(best):
            result[(int(ep["season"]), int(ep["episode"]))] = ep
        return result
    except Exception:  # noqa: BLE001
        return {}
    finally:
        if client is not None:
            client.close()


def fetch_episode_runtimes(cfg: Config, show_name: str) -> dict[tuple[int, int], float]:
    info = fetch_episode_info(cfg, show_name)
    out: dict[tuple[int, int], float] = {}
    for key, ep in info.items():
        try:
            runtime = float(ep.get("runtime") or 0.0)
        except (TypeError, ValueError):
            runtime = 0.0
        if runtime > 0:
            out[key] = runtime
    return out


def derive_season_lengths(client: MetadataClient, candidate: TitleCandidate,
                          max_episode: int) -> tuple[list[int], str]:
    """Derive season_lengths matching the highest cumulative episode number in the source."""
    if max_episode <= 0:
        return [1], ""
    try:
        seasons = client.get_tv_seasons(candidate)
    except MetadataError as exc:
        return [max_episode], f"Could not load season details ({exc}); using one season."
    if not seasons:
        return [max_episode], "No season details found; using one season."
    chosen: list[int] = []
    cumulative = 0
    for _num, count in sorted(seasons):
        chosen.append(count)
        cumulative += count
        if cumulative == max_episode:
            return chosen, ""
        if cumulative > max_episode:
            break
    return [max_episode], (
        f"Metadata has seasons {[c for _, c in seasons]}, which does not match "
        f"{max_episode} source episodes; using one season of {max_episode}.")


def scan_unconfigured_series(cfg: Config) -> list[dict]:
    """Find source folders that look like TV show disc sets but are not configured yet."""
    root = cfg.paths.source_root
    if not root.exists():
        return []
    known = {k.lower() for k in cfg.series.keys()}
    ignore = {x.lower() for x in cfg.ignore_source_folders}
    skip_names = {"BDMV", "CERTIFICATE", "MAKEMKV", "AACS", "STREAM", "#recycle"}
    video_exts = {".iso", ".mkv", ".mp4", ".m2ts", ".avi", ".mov", ".ts", ".wmv", ".m4v"}
    results: list[dict] = []
    for top in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not top.is_dir() or top.name.startswith((".", "#")):
            continue
        if top.name.lower() in known or top.name.lower() in ignore:
            continue
        parents = [top]
        try:
            for child in top.iterdir():
                if (child.is_dir() and child.name not in skip_names
                        and not child.name.startswith((".", "#"))):
                    parents.append(child)
        except OSError:
            continue
        disc_dirs = []
        for parent in parents:
            try:
                for child in parent.iterdir():
                    if child.is_dir() and DISC_RE.search(child.name):
                        disc_dirs.append(child)
            except OSError:
                continue
        if not disc_dirs:
            continue
        media = []
        for dd in disc_dirs:
            try:
                media.extend(p for p in dd.iterdir()
                             if p.is_file() and p.suffix.lower() in video_exts)
            except OSError:
                pass
        if not media:
            continue
        strategy = ("disc_cumulative"
                    if all(p.suffix.lower() == ".iso" for p in media)
                    else "files_cumulative")
        max_end = max(int(DISC_RE.search(dd.name).group(3)) for dd in disc_dirs)
        results.append({
            "source_folder": top.name,
            "display": str(top.relative_to(root)),
            "strategy": strategy,
            "max_episode": max_end,
        })
    return results
