# BitVault

**BitVault** is a simple Windows desktop app + Python tool that converts your
movie and TV library to modern **HEVC 10-bit MKV** files with HandBrakeCLI and
places them correctly in your **Plex** folders.

It is designed for people who want the best of their original media (surround
audio, all languages, subtitles, chapters) without manually fighting
HandBrake presets or Plex naming rules.

> ### AI-generated project — please read before using
>
> This project (code, configuration examples and documentation) was generated
> with the assistance of an AI coding agent (**OpenCode**, model
> **DeepSeek V4.1 Flash**) and reviewed/tested by its maintainer. AI-generated
> software can contain mistakes or unsafe defaults. Please review the code,
> start with **Preview only (dry-run)**, keep backups, and decide for yourself
> whether it fits your setup. It is provided without any warranty; see the
> safety notes at the bottom of this file.

- **Simple app**: type a movie or TV show name, add it to the queue and click
  **Start queue**. You can watch the live progress and log.
- **Overnight-friendly**: keeps Windows awake while a job is running (both in
  the GUI, enabled by default, and in CLI runs via `transcode.py --run`; use
  `--allow-sleep` to disable it in the CLI) and can perform an action after the
  queue finishes: do nothing, sleep, hibernate or shut down (with a 60-second
  shutdown delay).
- **Online metadata for new titles**: for a new movie or TV show you only need a
  source folder with the title. BitVault looks up the title, release year and
  overview via **TMDB** (movies + TV; free API key) and **TVmaze** (TV, no key
  needed), lets you confirm the match in a dialog, and creates the correct Plex
  folder/file name automatically.
- **Safe by default**: nothing is overwritten until the new file is encoded,
  verified and the old Plex file has been backed up.
- **Drag-free**: all settings live in one readable `config.toml` file.
- **No Python packages needed**: only the standard library (Python 3.11+).

---

## What it does

1. Reads movies / TV shows from a **source share** (Disc images, BDMV folders,
   MKV/MP4 files). The source is treated as **read-only**.
2. Analyses the source with HandBrakeCLI + ffprobe.
3. Encodes with HandBrakeCLI:
   - **Video:** HEVC 10-bit (NVIDIA NVENC if available, software x265 fallback),
     quality chosen per resolution, never upscales, deinterlaces when needed.
   - **Audio:** keeps every language and the highest quality; supported codecs
     are passed through bit-for-bit (AC3, E-AC3, TrueHD, DTS, DTS-HD, AAC,
     FLAC, Opus, ...). When possible an extra AAC stereo compatibility track is
     added for surround sources.
   - **Subtitles:** all embedded subtitle tracks are kept as soft subtitles
     (SRT, ASS, PGS, VobSub) in the MKV container.
   - **Chapters** are preserved.
4. Verifies the result with ffprobe (duration, video codec, audio/subtitle
   tracks, chapters).
5. Backs up the old Plex file, uploads the new MKV, verifies it again and only
   then removes the old file.
6. Names everything according to Plex conventions and tracks completed work in
   a local SQLite database, so interrupted runs can safely be resumed.

---

## Requirements

- Windows 10/11 on the machine that does the encoding
- Python 3.11 or newer (the project `.venv` is fine)
- [HandBrakeCLI](https://handbrake.fr/downloads2.php) (CLI, not just the GUI app)
- [FFmpeg / ffprobe](https://ffmpeg.org/download.html)
- Network access to your source share and Plex media folders (SMB/UNC paths or
  mapped drives)

Install the tools with `winget`:

```powershell
winget install HandBrake.HandBrake.CLI
winget install Gyan.FFmpeg
```

The app finds the tools automatically in `PATH` or in the WinGet package
folder; you can also set full paths in `config.toml`.

---

## Quick start (for non-technical users)

1. Copy `config.example.toml` to `config.toml`.
2. Open `config.toml` in Notepad and fill in your own folder paths:
   - `source_root`: folder with your original movies / series
   - `movies_dest`, `series_dest`, `docs_dest`: your Plex media folders
   - `work_dir`: a fast local disk with free space for temporary copies
     (for example `D:\MediaWork`)
   - `backup_dir`: where replaced Plex files are backed up
3. Start the app:
   - Double-click the **BitVault** shortcut on the desktop, or
   - Double-click `start_bitvault.bat`, or
   - Run `pythonw gui.py`, or
   - In PyCharm: right-click `gui.py` and choose **Run 'gui'**.
4. Type a movie or series name in the search box.
5. Pick a result, choose **Run (convert and place in Plex)** or **Preview only
   (dry-run)** and click **Add to queue**.
6. Click **Start queue** and watch the status, progress and live log.

On first start BitVault asks for a free **TMDB API key** and shows the steps
(including clickable links) inside the app (**API keys & help** button in the
top-right corner). TV shows also work without any key via TVmaze. The key is
stored locally in `secrets.json` (ignored by Git) and is never uploaded.

When requesting the TMDB key, TMDB asks for an **Application URL** — no website
is needed. Fill in your GitHub repository URL (`https://github.com/Urtrex/BitVault`)
or simply `http://localhost`; use `BitVault` as Application Name and a short
description (e.g. "Personal media library converter") as Application Summary.

TMDB gives you an **API Key (v3 auth)** and a **Read Access Token (v4 auth)**.
You only need **one** of them: paste either value into the same field in the app.
BitVault stores it in `secrets.json` (no separate storage needed) and chooses the
right authentication method automatically. When you click **Save & test & continue**,
BitVault tests the key immediately with TMDB and only saves it when it works; an
invalid key shows an error and stays in the dialog so you can correct it.

> **Tip:** try **Preview only (dry-run)** first. It shows exactly what would be
> encoded and where it would be placed, without changing anything.

### Command line (optional)

```powershell
# Preview for one series (no changes)
.\.venv\Scripts\python.exe transcode.py --config config.toml --only "My Show (Discs)" --dry-run

# CLI runs also prevent Windows sleep automatically. To allow sleep anyway:
#   ... --run --allow-sleep

# Actually process it
.\.venv\Scripts\python.exe transcode.py --config config.toml --only "My Show (Discs)" --run

# Only the first 2 discs (useful for testing)
.\.venv\Scripts\python.exe transcode.py --config config.toml --only "My Show (Discs)" --run --max-discs 2

# Retry specific disc(s) only (e.g. after a fixed network error)
.\.venv\Scripts\python.exe transcode.py --config config.toml --only "My Show (Discs)" --run --discs 20
```

Re-running `--run` after an interruption is safe: finished files are skipped
using `state.db`.

---

## How the app works

- **Search box**: shows configured series and movie entries found on the
  source share. Movies are matched automatically to the existing folder/file in
  your Plex Movies library (including collections and multi-part movies).
  Entries without a unique Plex destination are marked with a warning and are
  not added to the queue.
- **Queue**: tasks run one after another. You can reorder them, remove them,
  clear finished ones, and the queue is saved locally in `queue.json`.
- **Stop**: stops the queue after the current task/episode finishes (the
  current file is never left half-replaced).
- **Run options**:
  - *Keep computer awake while running* uses the Windows
    `SetThreadExecutionState` API so the machine does not go to sleep while
    encoding.
  - *After the queue finishes* can put the computer to sleep, hibernate or shut
    it down. By default the action only runs when every task succeeded; if
    errors occurred or you pressed Stop, it is skipped.
  - These preferences are stored locally in `ui_settings.json`.
- **Start all shows**: one click queues every TV show configured under `[series]`
  in `config.toml` (skipping shows already waiting/running) and starts the queue,
  so you can follow all of them in the queue progress and live log. Progress counts
  multi-episode files by their number of episodes, so every show reaches 100%.
- **Online metadata for new movies/TV shows**: unresolved movie entries and
  unconfigured TV disc sets get a lookup button flow. A confirmation dialog shows
  the metadata candidates (title, year, original title, provider, overview) so
  you can pick the right match. The result is queued as a normal task.
- **API keys & help**: a documentation dialog in the app explains how to get a
  free TMDB key (with a button to open the TMDB API settings page) and that
  TVmaze needs no key. Keys live in `secrets.json`, lookups are cached in
  `metadata_cache.db` for 30 days.
- **Live log**: everything is also written to `logs/`.

---

## Configuration (`config.toml`)

See `config.example.toml` for a fully commented example.

### `[paths]`
| Key | Meaning |
|---|---|
| `source_root` | Source share/folder with original media (read-only) |
| `movies_dest` | Plex Movies library folder |
| `series_dest` | Plex TV Shows library folder |
| `docs_dest` | Plex Documentaries folder |
| `work_dir` | Local temporary work folder |
| `backup_dir` | Backup folder for replaced Plex files |
| `state_db` | SQLite state file (relative to the project) |
| `log_dir` | Log folder (relative to the project) |

### `[tools]`
`handbrakecli` and `ffprobe` executable names or full paths.

### `[encoding]`
- `encoders`: preference order, e.g. `['nvenc_h265_10bit', 'x265_10bit']`
- `preset_nvenc` / `preset_x265`: encoder speed/quality presets
- `quality`: HandBrake RF value per resolution class (`sd`, `hd720`,
  `hd1080`, `uhd4k`; lower = better quality / bigger file)
- `decomb`: enable HandBrake's adaptive deinterlacer
- `container`: `av_mkv`
- `max_parallel_encodes`: number of simultaneous HandBrake jobs per disc
- `duration_tolerance_seconds`: allowed duration difference during verification

### `[audio]`
- `passthrough_codecs`: codecs copied without re-encoding
- `add_stereo_aac`: add an extra AAC stereo track for surround sources
- `stereo_bitrate`, `surround_bitrate`, etc.

### `[subtitles]`
- `keep_all_embedded`: keep all embedded subtitle tracks
- `include_external_subs`, `srt_codeset`

### `[series."Source Folder"]` with `disc_auto` example
```toml
[series."My Long Show (series)"]
show = 'My Long Show'
strategy = 'disc_auto'
min_episode_minutes = 20
max_episode_minutes = 110
typical_episode_minutes = 44.5
prefer_surround_audio = false
backup_existing = true
```

### `[metadata]`
Online lookup for new titles:

| Key | Meaning |
|---|---|
| `provider` | `tmdb` (movies + TV) |
| `language` | TMDB language for titles/overviews, e.g. `en-US` or `nl-NL` |
| `tvmaze_fallback` | Use keyless TVmaze for TV shows when TMDB has no key/fails |
| `cache_file` | Local SQLite response cache (default `metadata_cache.db`) |
| `timeout_seconds` | HTTP timeout for metadata requests |
| `tmdb_api_key` | Optional key in local `config.toml` (or env `BITVAULT_TMDB_API_KEY`; the GUI saves it to `secrets.json`) |

### `[safety]`
- `delete_backups_on_success` (default `true`): temporary local copies (ISO
  copies, encoded temp files, `.part` files) are **always permanently deleted**
  after each disc/task — they bypass the Windows Recycle Bin. Old Plex files
  are backed up while a job runs, and after a fully successful job those backup
  copies are also permanently deleted to free disk space. Set this to `false`
  if you want to keep the backups.

### `[movies]`
`ignore_source_folders`: source folders that should not be offered as movies
(personal projects, TV show sources that are not configured yet, etc.).

### `[series."Source Folder Name"]`
One table per series source folder. Important keys:

| Key | Meaning |
|---|---|
| `show` | Destination Plex show name (e.g. `My Show`, or `Another Show (2009)`) |
| `strategy` | `disc_cumulative` (disc images with cumulative episode ranges), `disc_auto` (automatic disc-to-episode mapping for multi-season sets) or `files_cumulative` (separate MKV/MP4 files per disc folder) |
| `min_episode_minutes` / `max_episode_minutes` | duration filter to recognise real episodes and skip play-all/extra features |
| `prefer_surround_audio` | when true, only surround-audio titles count as episodes (skips stereo bonus featurettes) |
| `backup_existing` | back up the old Plex file before replacing it |
| `season_lengths` | for new shows not in Plex yet, e.g. `[10]` or `[24, 24, 25]` |
| `typical_episode_minutes` | (`disc_auto`) reference episode length used to count a double-length title as 2 episodes |
| `match_by_duration` | (`disc_auto`) match source titles to existing Plex files by ffprobe duration; skips extras automatically |
| `use_disc_label_counts` | (`disc_auto`) trim episode candidates to the episode range written on the disc folder |
| `skip_disc_labels` | disc folder name parts to ignore (e.g. `['Bonus']`) |

#### Strategy: `disc_cumulative`
For series stored as ISO images in folders like `Disk 5 (25-30)`. The range
maps onto the existing Plex episodes of the show; double-length titles become
multi-episode files like `My Show - S01E16-E17.mkv`. Existing `.mp4` files are
backed up and replaced by `.mkv` files with the same episode name.

#### Strategy: `disc_auto`
For shows with many season/part/disc folders where folder names do not contain reliable
cumulative episode ranges. Source folders like `Season 1`, `Serie 1`, `Part 2`,
`Disc 1`, `Disk 3` are detected from the path and processed in order.

- **Default (sequential):** episode titles on each disc are detected by duration
  (`min_episode_minutes`/`max_episode_minutes`, optional `typical_episode_minutes` for
  double-length episodes) and assigned in order to the existing Plex episodes of that
  season. Extra or bonus discs without episode titles are skipped automatically.
- **`match_by_duration = true`:** BitVault reads the durations of the existing Plex
  files with ffprobe and matches each source title to the Plex file with the same
  duration. This is ideal for shows with inconsistent bonus features or multi-part
  episodes; unmatched bonus titles are ignored.
- **`use_disc_label_counts = true`:** trims candidate titles to the episode range in the
  disc folder name (e.g. `Disc 2 (5-8)` expects 4 episode units).

#### Strategy: `files_cumulative`
For series stored as separate video files in disc folders (for example
`Disc 1 (1-5)` with `D1_t01.mkv` ... `D5_t05.mkv`). Play-all files (longer
than `max_episode_minutes`) are skipped automatically. New Plex folders are
created as `Series/<Show>/Season 01/<Show> - S01E01.mkv`.

---

## Naming rules

The tool follows Plex's official naming guidelines:

- **Movies:** `Movies/Title (Year)/Title (Year).mkv`, replacing the existing
  `Title (Year).mp4` in the same folder.
- **TV shows:** `Series/Show/Season 01/Show - S01E01.mkv`; multi-episode
  files use `Show - S01E16-E17.mkv`.
- **Extras/bonus material:** placed in Plex-recognised extra folders
  (`Featurettes`, `Interviews`, `Other`, ...).

Plex supports MKV natively. Compared with MP4 it can store surround audio and
soft subtitles (PGS, VobSub, SRT, ASS) without loss. Whether playback is
"Direct Play" depends on the Plex client; Plex will remux/transcode when a
client does not support a stream.

---

## Project structure

```text
transcode.py                 CLI entry point (dry-run / run)
gui.py                       BitVault desktop app (search, queue, live progress)
start_bitvault.bat           Launcher for the desktop shortcut
bitvault.ico / bitvault.png  Application icon (multi-resolution .ico + PNG)
make_icon.py                 Regenerates bitvault.ico (needs Pillow)
config.example.toml          Example configuration (copy to config.toml)
bitvault/
  config.py                  TOML configuration loader
  tools.py                   Locate/check HandBrakeCLI and ffprobe
  hbscan.py                  HandBrakeCLI JSON scan parser
  analyzer.py                Chooses video/audio/subtitle settings and CLI args
  probe.py                   ffprobe wrapper + output verification
  handbrake.py               Runs HandBrakeCLI with logging
  transfer.py                Chunked copy/upload/backup with size verification
  power.py                   Windows sleep prevention + after-run power actions
  metadata.py                TMDB/TVmaze lookups, candidate ranking, cache
  state.py                   SQLite state (resume support, failures)
  series.py                  Series/disc discovery and episode mapping
  pipeline.py                Series runners (discs and separate files)
  movies.py                  Movie discovery, Plex matching and processing
```

---

## Sources and references

This project was built with the help of the following documentation, open-source
projects and community knowledge. Per inspiration source we also list **what we
actually used from it**, so readers can see where ideas came from.

### HandBrake (official documentation)
- HandBrakeCLI command line reference:
  <https://handbrake.fr/docs/en/latest/cli/command-line-reference.html>
  - **Used for:** CLI flags for encoders (`-e`), quality (`-q`), presets,
    decomb, anamorphic handling, chapters (`-m`), audio selection/mapping
    (`-a`, `-E`, `-B`, `-6`, `-A`), subtitle selection (`-s`, `--srt-*`,
    `--subtitle-*`) and machine-readable scanning (`--scan`, `--json`).
- HandBrake container formats (MKV, subtitles, audio):
  <https://handbrake.fr/docs/en/1.7.0/technical/containers.html>
  - **Used for:** choosing MKV (`av_mkv`) as the output container because it
    supports soft PGS/VobSub/SRT/ASS subtitles, chapters and surround audio
    codecs.
- HandBrake surround sound guide (passthrough / downmix):
  <https://handbrake.fr/docs/en/latest/advanced/surround-sound.html>
  - **Used for:** the audio strategy: passthrough of AC3, E-AC3, DTS, DTS-HD,
    TrueHD, AAC, FLAC, Opus, etc. where possible, with a fallback AC3/AAC
    encode and optional stereo compatibility track.
- HandBrake downloads: <https://handbrake.fr/downloads2.php>

### Plex (official support documentation)
- Naming and organizing TV show files:
  <https://support.plex.tv/articles/naming-and-organizing-your-tv-show-files/>
  - **Used for:** `Show (Year)/Season 01/Show (Year) - s01e01.ext` naming,
    multi-episode naming (`s01e01-e02`), season and specials folders, folder
    vs. file naming for the Plex TV Series agent.
- Naming and organizing movie files:
  <https://support.plex.tv/articles/naming-and-organizing-your-movie-media-files/>
  - **Used for:** the movie layout `Movies/Title (Year)/Title (Year).ext` and
    matching existing Plex movie files/folders when replacing them.
- Local files for TV show trailers and extras:
  <https://support.plex.tv/articles/local-files-for-tv-show-trailers-and-extras/>
  - **Used for:** placing bonus material and commentary files in Plex-recognised
    extra folders (`Featurettes`, `Interviews`, `Other`, ...).
- Supported media formats:
  <https://support.plex.tv/articles/204377253-what-media-formats-are-supported/>
  - **Used for:** confirming that MKV is suitable for Plex and understanding
    client-dependent Direct Play / remuxing behaviour.

### Online metadata APIs
- **TMDB (The Movie Database) API**: <https://developer.themoviedb.org/docs>
  - **What we used:** movie and TV search (`/search/movie`, `/search/tv`),
    release/first-air years, overviews, original titles and TV season details
    (`/tv/{id}`). TMDB requires a free API key; responses are cached locally.
  - Attribution: *This product uses the TMDB API but is not endorsed or certified by TMDB.*
- **TVmaze API**: <https://www.tvmaze.com/api>
  - **What we used:** keyless TV show search and episode lists to derive season
    lengths; used as the automatic TV fallback (rate-limited per IP).

### FFmpeg / ffprobe
- FFmpeg documentation: <https://ffmpeg.org/ffmpeg.html>
- ffprobe documentation: <https://ffmpeg.org/ffprobe.html>
  - **Used for:** output verification with `ffprobe -print_format json
    -show_format -show_streams -show_chapters` (duration, video codec,
    resolution, audio/subtitle track counts, chapters) after encoding and after
    uploading to the NAS.

### Python standard library
- `tomllib`: <https://docs.python.org/3/library/tomllib.html> — reading
  `config.toml` without third-party packages.
- `tkinter`: <https://docs.python.org/3/library/tkinter.html> — the desktop
  GUI (search, queue, live progress/log).
- `sqlite3`: <https://docs.python.org/3/library/sqlite3.html> — resume/state
  database (`state.db`).
- `subprocess`, `concurrent.futures`, `threading`, `queue`: <https://docs.python.org/3/library/>

### Inspiration projects — and what we used from them
- **pyhandbrake** — Python wrapper around HandBrakeCLI:
  <https://github.com/dominicprice/pyhandbrake>
  - **What we used:** the idea of driving HandBrakeCLI from Python and reading
    its JSON scan output (`--scan --json`, `"JSON Title Set"`) to discover
    titles, tracks and progress. We wrote our own small `subprocess` wrapper
    (`hbscan.py`, `handbrake.py`) instead of depending on the package, because
    this project has no third-party Python dependencies.
- **BrakeSmith** — safety-first batch HEVC transcoding with HandBrakeCLI +
  ffprobe: <https://github.com/me-cedric/BrakeSmith>
  - **What we used:** the safety workflow: plan first, encode to a separate
    output, validate the result with ffprobe (codec, duration, tracks,
    chapters) before publishing, keep the source when something fails, keep a
    durable resume state, and replace the existing Plex file only after the new
    file is verified and the old file is backed up.
- **handbrake-batch-transcoder-win** — Windows batch transcoder:
  <https://github.com/e2m32/handbrake-batch-transcoder-win>
  - **What we used:** the idea of configurable tool paths, skipping files that
    are already processed, and per-run/per-file logging; our implementation is
    a rewrite in Python with a queue GUI instead of a console batch menu.
- **Unmanic plugins** — library optimiser plugin collection:
  <https://github.com/Unmanic/unmanic-plugins>
  - **What we used:** stream-selection ideas based on codec, channel layout and
    language from media probe data, including keeping all languages, keeping
    the best surround audio track and adding an extra AAC stereo track for
    client compatibility.
- **Tdarr plugins** — transcoding automation plugins:
  <https://github.com/HaveAGitGat/Tdarr_Plugins>
  - **What we used:** the pattern of inspecting audio/subtitle stream properties
    per file and filtering or reordering streams before transcoding, instead of
    applying one blunt global preset.

### Tool packages
- HandBrakeCLI via WinGet: `HandBrake.HandBrake.CLI`
- FFmpeg (with ffprobe) via WinGet: `Gyan.FFmpeg`

---

## Safety notes

- Always try **Preview only (dry-run)** first, especially with a new
  configuration.
- The source share is never modified.
- Replaced Plex files are backed up to `backup_dir` while the job runs. After a
  fully successful job the backup copies and all temporary working copies are
  permanently deleted (not moved to the Recycle Bin), so no disk space is left
  behind. Set `delete_backups_on_success = false` in `[safety]` if you prefer
  to keep the backups.
- Do not run two jobs that process the same episodes/movies at the same time.
- This is an independent community project and is not affiliated with HandBrake
  or Plex.
