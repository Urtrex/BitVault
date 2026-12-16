"""Unit tests for manual movie mappings."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bitvault.movie_mappings import (
    get_movie_mapping, load_movie_mappings, movie_mappings_path,
    set_movie_mapping,
)
from bitvault.movies import find_movie_plex_files, resolve_movie, scan_movie_entries


class MovieMappingTests(unittest.TestCase):
    def _cfg(self) -> SimpleNamespace:
        root = Path(tempfile.mkdtemp())
        source = root / "source"
        movies = root / "plex"
        source.mkdir()
        movies.mkdir()
        return SimpleNamespace(
            base_dir=root,
            paths=SimpleNamespace(
                source_root=source,
                movies_dest=movies,
                backup_dir=root / "backup",
            ),
            series={},
            ignore_source_folders=[],
        )

    def test_save_load_and_lookup(self) -> None:
        cfg = self._cfg()
        set_movie_mapping(cfg, "Movie/Main", "replace", "Movie Folder/Movie.mp4")
        set_movie_mapping(cfg, "Movie/BONUS", "ignore")
        self.assertTrue(movie_mappings_path(cfg).exists())
        mappings = load_movie_mappings(cfg)
        self.assertEqual(get_movie_mapping(mappings, "Movie/Main"),
                         {"mode": "replace", "plex_file": "Movie Folder/Movie.mp4"})
        self.assertEqual(get_movie_mapping(mappings, "movie\\bonus"),
                         {"mode": "ignore"})

    def test_scan_mapping_ignore_and_replace(self) -> None:
        cfg = self._cfg()
        main_src = cfg.paths.source_root / "Fantastic Beasts" / "MAIN"
        bonus_src = cfg.paths.source_root / "Fantastic Beasts" / "BONUS"
        (main_src / "BDMV").mkdir(parents=True)
        (bonus_src / "BDMV").mkdir(parents=True)
        plex_folder = cfg.paths.movies_dest / "Fantastic Beasts"
        plex_folder.mkdir()
        main_file = plex_folder / "Fb Main.mp4"
        other_file = plex_folder / "Fb Extended.mp4"
        main_file.write_bytes(b"main")
        other_file.write_bytes(b"extended")

        entries = scan_movie_entries(cfg)
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(e.target is None for e in entries))
        self.assertTrue(all("multiple Plex files (2)" in e.info for e in entries))
        self.assertEqual(len(find_movie_plex_files(cfg, "Fantastic Beasts/MAIN")), 2)

        set_movie_mapping(cfg, "Fantastic Beasts/MAIN", "replace",
                          "Fantastic Beasts/Fb Main.mp4")
        set_movie_mapping(cfg, "Fantastic Beasts/BONUS", "ignore")
        entries = scan_movie_entries(cfg)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertIsNotNone(entry.target)
        self.assertEqual(entry.target.old_path, main_file)
        self.assertEqual(entry.target.target_path, plex_folder / "Fb Main.mkv")
        self.assertIn("manual mapping", entry.info)

        resolved = resolve_movie(cfg, "Fantastic Beasts/MAIN")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.target.old_path, main_file)
        self.assertIsNone(resolve_movie(cfg, "Fantastic Beasts/BONUS"))

    def test_mapped_file_missing_is_reported(self) -> None:
        cfg = self._cfg()
        (cfg.paths.source_root / "Old" / "BDMV").mkdir(parents=True)
        set_movie_mapping(cfg, "Old", "replace", "Plex/Old.mp4")
        entries = scan_movie_entries(cfg)
        self.assertEqual(len(entries), 1)
        self.assertIsNone(entries[0].target)
        self.assertIn("mapped Plex file not found", entries[0].info)


if __name__ == "__main__":
    unittest.main()
