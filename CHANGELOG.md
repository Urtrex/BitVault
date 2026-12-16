# Changelog

## Unreleased

- Skip completed shows/discs before copying or scanning.
- SQLite cache for HandBrake scans and media durations.
- Duration/metadata-driven `disc_auto` mapping fallback, mapping preview and overrides.
- Queue progress bars, ETA/speed, pause/resume, retry failed, task editing and log links.
- Single-instance lock shared by GUI and CLI.
- Preflight/config validation and Series manager in the GUI.
- TMDB key storage in Windows Credential Manager with `secrets.json` fallback.
- Metadata-based Plex rename preview/apply with JSON manifest.
- Documentaries destination (`destination = 'docs'`) and `files_boxset` strategy.
- JSON/HTML job reports, startup temp/backup cleanup and configurable copy prefetch.
- MIT license, contributing guide, changelog, issue templates and CI workflow.
- Queue all movies button, manual mapping for multi-file Plex movie folders, ignore bonus sources, and metadata fallback for empty Plex folders.
