"""Core unit tests (stdlib unittest, no external dependencies)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bitvault.cache import MediaCache, media_fingerprint
from bitvault.config import SeriesConfig
from bitvault.overrides import apply_overrides, parse_assignment
from bitvault.series import (
    DestFile, DestShowIndex, EpisodeTask, all_episodes_complete,
    auto_remaining, build_cumulative, prepare_auto_state,
)


class CoreTests(unittest.TestCase):
    def test_episode_coverage_multi_episode_mkv(self) -> None:
        root = Path(tempfile.mkdtemp())
        season = root / "Season 01"
        season.mkdir()
        mkv = season / "Show - S01E01-E02.mkv"
        mkv.write_bytes(b"x")
        idx = DestShowIndex(season_dirs={1: season},
                            files=[DestFile(mkv, 1, 1, 2)], season_max={1: 2})
        eps = build_cumulative(idx.season_max)
        self.assertTrue(all_episodes_complete(idx, eps))
        mp4 = season / "Show - S01E03.mp4"
        mp4.write_bytes(b"y")
        idx.files.append(DestFile(mp4, 1, 3, 3))
        idx.season_max[1] = 3
        self.assertFalse(all_episodes_complete(idx, build_cumulative(idx.season_max)))

    def test_cache_fingerprint_and_duration(self) -> None:
        root = Path(tempfile.mkdtemp())
        a = root / "a.iso"
        b = root / "b.iso"
        a.write_bytes(b"abc" * 1000)
        b.write_bytes(b"abc" * 1000)
        self.assertEqual(media_fingerprint(a), media_fingerprint(b))
        cache = MediaCache(root / "cache.db")
        try:
            cache.put_duration(a, 123.0)
            self.assertEqual(cache.get_duration(a), 123.0)
        finally:
            cache.close()

    def test_overrides_parse_and_skip(self) -> None:
        self.assertEqual(parse_assignment("S01E02-E03"), (1, 2, 3))
        self.assertIsNone(parse_assignment("bad"))
        root = Path(tempfile.mkdtemp())
        season = root / "Show" / "Season 01"
        season.mkdir(parents=True)
        idx = DestShowIndex(season_dirs={1: season}, files=[], season_max={1: 1})
        task = EpisodeTask(title={"Index": 1}, duration=2700.0, season=1,
                           ep_start=1, ep_end=1, target=season / "Show - S01E01.mkv")
        scfg = SeriesConfig(source_folder="src", show="Show", strategy="disc_auto")
        out = apply_overrides([task], "Disc 1", "src",
                              {"src": {"Disc 1": {"1": "skip"}}},
                              idx, root / "backup", scfg, root / "Show")
        self.assertEqual(out, [])

    def test_auto_state_remaining(self) -> None:
        idx = DestShowIndex(season_dirs={}, files=[], season_max={1: 2})
        self.assertEqual(build_cumulative(idx.season_max), [(1, 1), (1, 2)])


if __name__ == "__main__":
    unittest.main()
