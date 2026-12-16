#!/usr/bin/env python3
"""BitVault — desktop app for converting movies and TV shows into Plex-ready MKV files.

Search for a movie or TV show, add it to the queue and let HandBrake do the work.
Can keep the computer awake during a long run and optionally sleep/hibernate/shut
down after the queue finishes.

Start via start_bitvault.bat, the desktop shortcut, PyCharm, or: pythonw gui.py
"""

from __future__ import annotations

import json
import os
import queue
import re
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from bitvault.config import SeriesConfig, load_config
from bitvault.metadata import (
    MetadataClient, MetadataError, MetadataKeyMissing, derive_season_lengths,
    load_tmdb_api_key, query_from_name, sanitize_title_for_path,
    save_tmdb_api_key, scan_unconfigured_series, test_tmdb_key,
    tmdb_key_source,
)
from bitvault.lock import LockError, SingleInstanceLock
from bitvault.maintenance import startup_cleanup
from bitvault.movie_mappings import (
    load_movie_mappings, normalize_entry_id, set_movie_mapping,
)
from bitvault.movies import (
    find_movie_plex_files, resolve_movie, run_movie_entry, scan_movie_entries,
)
from bitvault.overrides import (
    discard_override, load_overrides, parse_assignment, save_overrides,
)
from bitvault.pipeline import run_job
from bitvault.preflight import run_preflight
from bitvault.preview import build_series_preview
from bitvault.rename_plex import apply_rename_entries, build_rename_preview
from bitvault.series_manager import (
    append_series_config, discover_source_shows, propose_series_config,
)
from bitvault.power import AwakeGuard, perform_after_action
from bitvault.state import StateStore
from bitvault.tools import check_tools, resolve_tool
import webbrowser

APP_NAME = "BitVault"
PROJECT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT_DIR / "config.toml"
QUEUE_FILE = PROJECT_DIR / "queue.json"
SETTINGS_FILE = PROJECT_DIR / "ui_settings.json"
ICON_PNG = PROJECT_DIR / "bitvault.png"
ICON_ICO = PROJECT_DIR / "bitvault.ico"

MODE_RUN = "Run (convert and add to Plex)"
MODE_DRY = "Preview only (dry-run)"
AFTER_ACTIONS = ["Do nothing", "Sleep", "Hibernate", "Shut down"]
STATUS_MIGRATION = {
    "wachtend": "waiting",
    "bezig": "running",
    "klaar": "done",
    "fout": "error",
    "gestopt": "stopped",
}

# BitVault palette
BG = "#0F172A"
BG_PANEL = "#131A2D"
BG_INPUT = "#0B1222"
BORDER = "#243047"
FG = "#E2E8F0"
MUTED = "#94A3B8"
CYAN = "#38BDF8"
CYAN_LIGHT = "#7DD3FC"
GOLD = "#F59E0B"
GREEN = "#4ADE80"
RED = "#F87171"

class BitVaultGUI:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_NAME)
        self.root.geometry("1280x860")
        self.root.minsize(1080, 740)
        self.root.configure(bg=BG)

        self.cfg = None
        self.cfg_error: str | None = None
        self.hb = ""
        self.ffprobe = ""
        try:
            self.cfg = load_config(CONFIG_PATH)
            self.hb = resolve_tool(self.cfg.tools.handbrakecli, "HandBrakeCLI.exe")
            self.ffprobe = resolve_tool(self.cfg.tools.ffprobe, "ffprobe.exe")
            check_tools(self.hb, self.ffprobe)
        except Exception as exc:  # noqa: BLE001
            self.cfg_error = str(exc)

        self.instance_lock: SingleInstanceLock | None = None
        self.lock_error: str | None = None
        if self.cfg is not None:
            lock = SingleInstanceLock(self.cfg.base_dir / "bitvault.lock")
            try:
                lock.acquire()
                self.instance_lock = lock
            except LockError as exc:
                self.lock_error = str(exc)

        self.items: list[dict] = self._load_queue()
        self.ui_queue: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.running = False
        self.current_id: str | None = None
        self._drag_id: str | None = None
        self._drag_start_y = 0
        self._drag_moved = False

        self.results: list[dict] = []
        self.result_by_iid: dict[str, dict] = {}
        self.index_loading = False
        self._logo_img = None
        self._metadata_inflight: set[str] = set()
        self._metadata_prompt_dismissed = False
        self._bulk_lookup_queue: list[dict] = []
        self._bulk_lookup_active = False
        self._bulk_lookup_current: dict | None = None
        self._bulk_lookup_total = 0
        self._bulk_lookup_completed = 0
        self._bulk_flow_state: dict | None = None

        self._setup_style()
        self._build_ui()
        self._load_settings()
        if self.cfg is not None and not self.cfg_error and not self.lock_error:
            self._autofill_queue()
        self._refresh_tree()
        self.root.after(100, self._poll_ui)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._set_window_icon()
        if self.lock_error:
            self._append_log(self.lock_error)
            self.index_status.set("Another BitVault instance is running")
            self.root.after(250, lambda: messagebox.showerror(
                "Already running", self.lock_error or "Another BitVault instance is running."))
        if self.cfg_error:
            self._append_log(f"CONFIGURATION ERROR: {self.cfg_error}")
            self._append_log("Check config.toml and the tool paths.")
            self.index_status.set("Configuration error")
        else:
            self._append_log(f"{APP_NAME} ready. Config: {CONFIG_PATH}")
            try:
                startup_cleanup(self.cfg, log=self._append_log)
            except Exception as exc:  # noqa: BLE001
                self._append_log(f"Startup cleanup warning: {exc}")
            self._start_index_scan()
            if "--self-test" not in sys.argv:
                threading.Thread(target=self._startup_validation_worker,
                                 daemon=True).start()
                threading.Thread(target=self._startup_key_test_worker,
                                 daemon=True).start()
                self.root.after(700, self._maybe_prompt_metadata_setup)

    # ---------------------------------------------------------------- styling
    def _setup_style(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=BG_PANEL)
        style.configure("TLabel", background=BG, foreground=FG, font=("Segoe UI", 9))
        style.configure("Panel.TLabel", background=BG_PANEL, foreground=FG, font=("Segoe UI", 9))
        style.configure("Muted.TLabel", background=BG_PANEL, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Header.TLabel", background=BG, foreground="#FFFFFF", font=("Segoe UI", 20, "bold"))
        style.configure("SubHeader.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 10))
        style.configure("TLabelframe", background=BG_PANEL, bordercolor=BORDER,
                        lightcolor=BORDER, darkcolor=BORDER, relief="solid")
        style.configure("TLabelframe.Label", background=BG_PANEL, foreground=CYAN,
                        font=("Segoe UI", 10, "bold"))
        style.configure("TButton", background="#1E293B", foreground=FG,
                        bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
                        padding=(10, 6), font=("Segoe UI", 9), relief="flat")
        style.map("TButton",
                  background=[("disabled", "#172033"), ("active", "#334155")],
                  foreground=[("disabled", "#64748B")])
        style.configure("Accent.TButton", background=CYAN, foreground="#0B1222",
                        bordercolor=CYAN, lightcolor=CYAN, darkcolor=CYAN,
                        padding=(14, 7), font=("Segoe UI", 10, "bold"), relief="flat")
        style.map("Accent.TButton",
                  background=[("disabled", "#1E3A4F"), ("active", CYAN_LIGHT)],
                  foreground=[("disabled", "#64748B")])
        style.configure("Stop.TButton", background="#3B1F2B", foreground="#FCA5A5",
                        bordercolor="#7F1D1D", padding=(10, 6))
        style.map("Stop.TButton",
                  background=[("disabled", "#241A26"), ("active", "#5B2A3A")],
                  foreground=[("disabled", "#64748B")])
        style.configure("TEntry", fieldbackground=BG_INPUT, foreground=FG,
                        insertcolor=CYAN, bordercolor=BORDER, lightcolor=BORDER,
                        darkcolor=BORDER, padding=6)
        style.configure("TCombobox", fieldbackground=BG_INPUT, background="#1E293B",
                        foreground=FG, arrowcolor=CYAN, bordercolor=BORDER,
                        lightcolor=BORDER, darkcolor=BORDER, padding=5)
        style.map("TCombobox",
                  fieldbackground=[("readonly", BG_INPUT)],
                  foreground=[("readonly", FG)],
                  selectbackground=[("readonly", BG_INPUT)],
                  selectforeground=[("readonly", FG)])
        style.configure("TCheckbutton", background=BG_PANEL, foreground=FG,
                        font=("Segoe UI", 9), focuscolor=BG_PANEL)
        style.map("TCheckbutton", background=[("active", BG_PANEL)],
                  foreground=[("active", FG)])
        style.configure("Treeview", background=BG_INPUT, fieldbackground=BG_INPUT,
                        foreground=FG, bordercolor=BORDER, lightcolor=BORDER,
                        darkcolor=BORDER, rowheight=25, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", background="#1E293B", foreground=CYAN,
                        bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
                        relief="flat", font=("Segoe UI", 9, "bold"), padding=(6, 5))
        style.map("Treeview",
                  background=[("selected", "#164E63")],
                  foreground=[("selected", "#FFFFFF")])
        style.map("Treeview.Heading", background=[("active", "#26344D")])
        style.configure("Horizontal.TProgressbar", troughcolor="#1E293B",
                        background=CYAN, bordercolor=BORDER, lightcolor=CYAN,
                        darkcolor=CYAN, thickness=16)
        style.configure("Vertical.TScrollbar", background="#1E293B", troughcolor=BG_PANEL,
                        bordercolor=BG_PANEL, arrowcolor=CYAN)

    def _set_window_icon(self) -> None:
        try:
            if ICON_ICO.exists():
                self.root.iconbitmap(str(ICON_ICO))
                self.root.iconbitmap(default=str(ICON_ICO))
        except Exception:  # noqa: BLE001
            pass

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, style="TFrame", padding=16)
        outer.pack(fill="both", expand=True)

        # --- Header ---
        header = ttk.Frame(outer, style="TFrame")
        header.pack(fill="x", pady=(0, 12))
        if ICON_PNG.exists():
            try:
                img = tk.PhotoImage(file=str(ICON_PNG))
                factor = max(1, img.width() // 52)
                self._logo_img = img.subsample(factor, factor)
                tk.Label(header, image=self._logo_img, bg=BG, bd=0).pack(side="left", padx=(0, 12))
            except Exception:  # noqa: BLE001
                self._logo_img = None
        title_box = ttk.Frame(header, style="TFrame")
        title_box.pack(side="left", fill="x", expand=True)
        ttk.Label(title_box, text=APP_NAME, style="Header.TLabel").pack(anchor="w")
        ttk.Label(title_box, text="Turn movies and TV shows into Plex-ready HEVC MKV files.",
                  style="SubHeader.TLabel").pack(anchor="w")
        meta_frame = ttk.Frame(header, style="TFrame")
        meta_frame.pack(side="right")
        ttk.Button(meta_frame, text="API keys & help", style="Accent.TButton",
                   command=lambda: self._open_api_dialog(first_run=False)).pack(side="right")
        ttk.Button(meta_frame, text="Preflight check",
                   command=self._open_preflight_dialog).pack(side="right", padx=(0, 8))
        ttk.Button(meta_frame, text="Plex names",
                   command=self._open_plex_rename_dialog).pack(side="right", padx=(0, 8))
        self.metadata_status = tk.StringVar(value="")
        ttk.Label(meta_frame, textvariable=self.metadata_status,
                  style="SubHeader.TLabel").pack(side="right", padx=(0, 10))

        # --- Two-column body ---
        body = ttk.Frame(outer, style="TFrame")
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=3, uniform="cols")
        body.columnconfigure(1, weight=2, uniform="cols")
        body.rowconfigure(0, weight=1)
        left = ttk.Frame(body, style="TFrame")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        right = ttk.Frame(body, style="TFrame")
        right.grid(row=0, column=1, sticky="nsew", padx=(8, 0))

        # --- Search / results ---
        search_frame = ttk.LabelFrame(left, text="1 · Find a movie or TV show", padding=10)
        search_frame.pack(fill="x")

        row1 = ttk.Frame(search_frame, style="Panel.TFrame")
        row1.pack(fill="x")
        ttk.Label(row1, text="Search:", style="Panel.TLabel").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(row1, textvariable=self.search_var, width=38)
        self.search_entry.pack(side="left", padx=(6, 8))
        self.search_entry.bind("<KeyRelease>", lambda _e: self._refresh_results())
        self.search_entry.bind("<Return>", lambda _e: self._refresh_results())
        ttk.Button(row1, text="Search", command=self._refresh_results).pack(side="left")
        ttk.Button(row1, text="Refresh", command=self._start_index_scan).pack(side="left", padx=(6, 0))

        row_status = ttk.Frame(search_frame, style="Panel.TFrame")
        row_status.pack(fill="x", pady=(6, 0))
        self.index_status = tk.StringVar(value="Scanning library...")
        ttk.Label(row_status, textvariable=self.index_status, style="Muted.TLabel").pack(side="left")

        row2 = ttk.Frame(search_frame, style="Panel.TFrame")
        row2.pack(fill="both", expand=True, pady=(8, 0))
        cols = ("type", "show", "source", "target", "info")
        self.results_tree = ttk.Treeview(row2, columns=cols, show="headings", height=6,
                                         selectmode="browse")
        heads = {"type": "Type", "show": "Title", "source": "Source",
                 "target": "Plex destination", "info": "Info"}
        widths = {"type": 62, "show": 165, "source": 210, "target": 225, "info": 175}
        for c in cols:
            self.results_tree.heading(c, text=heads[c])
            self.results_tree.column(c, width=widths[c], anchor="w",
                                     stretch=(c in ("source", "target", "info")))
        self.results_tree.pack(side="left", fill="both", expand=True)
        rsb = ttk.Scrollbar(row2, orient="vertical", command=self.results_tree.yview)
        rsb.pack(side="right", fill="y")
        self.results_tree.configure(yscrollcommand=rsb.set)
        self.results_tree.tag_configure("warn", foreground=GOLD)
        self.results_tree.bind("<Double-1>", lambda _e: self._add_selected_result())

        row3 = ttk.Frame(search_frame, style="Panel.TFrame")
        row3.pack(fill="x", pady=(8, 0))
        ttk.Label(row3, text="Mode:", style="Panel.TLabel").pack(side="left")
        self.mode_var = tk.StringVar(value=MODE_RUN)
        ttk.Combobox(row3, textvariable=self.mode_var, state="readonly", width=30,
                     values=[MODE_RUN, MODE_DRY]).pack(side="left", padx=(6, 10))
        ttk.Button(row3, text="Add to queue", style="Accent.TButton",
                   command=self._add_selected_result).pack(side="left")

        row4 = ttk.Frame(search_frame, style="Panel.TFrame")
        row4.pack(fill="x", pady=(8, 0))
        ttk.Label(row4, text="Queue all:", style="Panel.TLabel").pack(side="left")
        ttk.Button(row4, text="Add all movies", command=self._add_all_movies).pack(
            side="left", padx=(6, 0))
        ttk.Button(row4, text="Start all shows", command=self._start_all_shows).pack(
            side="left", padx=(6, 0))
        ttk.Label(row4, text="Tools:", style="Panel.TLabel").pack(side="left", padx=(16, 0))
        ttk.Button(row4, text="Mapping preview", command=self._open_mapping_preview).pack(
            side="left", padx=(6, 0))
        ttk.Button(row4, text="Series manager", command=self._open_series_manager).pack(
            side="left", padx=(6, 0))

        # --- Queue ---
        q_frame = ttk.LabelFrame(left, text="2 · Queue", padding=10)
        q_frame.pack(fill="both", expand=True, pady=(10, 0))
        qcols = ("order", "source", "show", "mode", "status", "progress", "eta",
                 "speed", "action")
        self.tree = ttk.Treeview(q_frame, columns=qcols, show="headings", height=8,
                                 selectmode="browse")
        qheads = {"order": "#", "source": "Source", "show": "Title", "mode": "Mode",
                  "status": "Status", "progress": "Progress", "eta": "ETA",
                  "speed": "Speed", "action": "Current action"}
        qwidths = {"order": 34, "source": 115, "show": 115, "mode": 48, "status": 62,
                   "progress": 88, "eta": 52, "speed": 72, "action": 140}
        for c in qcols:
            self.tree.heading(c, text=qheads[c])
            self.tree.column(c, width=qwidths[c],
                             anchor=("center" if c == "order" else "w"),
                             stretch=(c == "action"))
        self.tree.pack(side="left", fill="both", expand=True)
        qsb = ttk.Scrollbar(q_frame, orient="vertical", command=self.tree.yview)
        qsb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=qsb.set)
        self.tree.tag_configure("done", foreground=GREEN)
        self.tree.tag_configure("error", foreground=RED)
        self.tree.tag_configure("running", foreground=CYAN)
        self.tree.tag_configure("stopped", foreground=GOLD)

        qbtns = ttk.Frame(left, style="TFrame")
        qbtns.pack(fill="x", pady=(10, 0))
        self.remove_btn = ttk.Button(qbtns, text="Remove", command=self._remove_selected)
        self.remove_btn.pack(side="left")
        self.up_btn = ttk.Button(qbtns, text="Move up", command=lambda: self._move(-1))
        self.up_btn.pack(side="left", padx=(6, 0))
        self.down_btn = ttk.Button(qbtns, text="Move down", command=lambda: self._move(1))
        self.down_btn.pack(side="left", padx=(6, 0))
        self.clear_btn = ttk.Button(qbtns, text="Clear finished", command=self._clear_done)
        self.clear_btn.pack(side="left", padx=(6, 0))
        self.mode_btn = ttk.Button(qbtns, text="Run/Preview",
                                    command=self._toggle_selected_mode)
        self.mode_btn.pack(side="left", padx=(6, 0))
        self.retry_btn = ttk.Button(qbtns, text="Retry failed", command=self._retry_failed)
        self.retry_btn.pack(side="left", padx=(6, 0))
        self.log_btn = ttk.Button(qbtns, text="Open log", command=self._open_selected_log)
        self.log_btn.pack(side="left", padx=(6, 0))
        self.tree.bind("<Double-1>", lambda _e: self._open_selected_log())
        self.queue_hint = tk.StringVar(
            value="Drag a row to reorder the queue, or click a row and use the buttons below.")
        ttk.Label(left, textvariable=self.queue_hint, style="SubHeader.TLabel",
                  justify="left", wraplength=700).pack(fill="x", pady=(6, 0))
        self.tree.bind("<ButtonPress-1>", self._on_queue_drag_start)
        self.tree.bind("<B1-Motion>", self._on_queue_drag_motion)
        self.tree.bind("<ButtonRelease-1>", self._on_queue_drag_end)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_buttons())

        # --- Run options ---
        opt_frame = ttk.LabelFrame(right, text="Run options", padding=10)
        opt_frame.pack(fill="x")
        self.keep_awake_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt_frame, text="Keep computer awake while running (prevent sleep)",
                        variable=self.keep_awake_var,
                        command=self._save_settings).pack(anchor="w")
        ttk.Label(opt_frame, text="After the queue finishes:", style="Panel.TLabel").pack(
            anchor="w", pady=(10, 2))
        self.after_action_var = tk.StringVar(value="Do nothing")
        after_combo = ttk.Combobox(opt_frame, textvariable=self.after_action_var,
                                   state="readonly", width=18, values=AFTER_ACTIONS)
        after_combo.pack(anchor="w")
        after_combo.bind("<<ComboboxSelected>>", lambda _e: self._save_settings())
        self.only_success_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt_frame, text="Only perform the after-action if all tasks succeeded",
                        variable=self.only_success_var,
                        command=self._save_settings).pack(anchor="w", pady=(8, 0))
        self.auto_fill_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt_frame,
                        text="Auto-fill queue with configured shows on startup",
                        variable=self.auto_fill_var,
                        command=self._save_settings).pack(anchor="w", pady=(8, 0))
        ttk.Label(opt_frame, foreground=MUTED,
                  text="Tip for long/overnight runs. Shutdown has a 60-second delay "
                       "(cancel with: shutdown /a).",
                  style="Muted.TLabel", wraplength=360).pack(anchor="w", pady=(8, 0))

        # --- Log ---
        log_frame = ttk.LabelFrame(right, text="Live log", padding=8)
        log_frame.pack(fill="both", expand=True, pady=(10, 0))
        self.log_text = tk.Text(log_frame, height=16, wrap="word", state="disabled",
                                font=("Consolas", 9), bg=BG_INPUT, fg="#CBD5E1",
                                insertbackground=CYAN, relief="flat", bd=0,
                                selectbackground="#164E63")
        self.log_text.pack(side="left", fill="both", expand=True)
        lsb = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        lsb.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=lsb.set)

        # --- Bottom controls ---
        ctrl = ttk.Frame(outer, style="TFrame")
        ctrl.pack(fill="x", pady=(14, 4))
        self.start_btn = ttk.Button(ctrl, text="▶ Start queue", style="Accent.TButton",
                                    command=self._start_queue)
        self.start_btn.pack(side="left")
        self.pause_btn = ttk.Button(ctrl, text="⏸ Pause", command=self._toggle_pause,
                                    state="disabled")
        self.pause_btn.pack(side="left", padx=(8, 0))
        self.stop_btn = ttk.Button(ctrl, text="■ Stop (after current task)", style="Stop.TButton",
                                   command=self._stop_queue, state="disabled")
        self.stop_btn.pack(side="left", padx=(8, 0))
        ttk.Button(ctrl, text="Open log folder", command=self._open_logs).pack(side="left", padx=(8, 0))
        self.progress = ttk.Progressbar(ctrl, mode="determinate", maximum=100)
        self.progress.pack(side="left", fill="x", expand=True, padx=(16, 8))
        self.progress_var = tk.StringVar(value="0 / 0")
        ttk.Label(ctrl, textvariable=self.progress_var, style="TLabel", width=18).pack(side="left")

        qprog = ttk.Frame(outer, style="TFrame")
        qprog.pack(fill="x", pady=(6, 0))
        ttk.Label(qprog, text="Queue progress:", style="TLabel").pack(side="left")
        self.total_progress = ttk.Progressbar(qprog, mode="determinate", maximum=100)
        self.total_progress.pack(side="left", fill="x", expand=True, padx=(8, 8))
        self.total_progress_var = tk.StringVar(value="0 / 0")
        ttk.Label(qprog, textvariable=self.total_progress_var, style="TLabel",
                  width=60).pack(side="left")

        self.current_var = tk.StringVar(value="No task running")
        ttk.Label(outer, textvariable=self.current_var, style="SubHeader.TLabel",
                  anchor="w").pack(fill="x")

    # -------------------------------------------------------------- settings
    def _load_settings(self) -> None:
        data = {}
        try:
            if SETTINGS_FILE.exists():
                data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = {}
        self.keep_awake_var.set(bool(data.get("keep_awake", True)))
        action = data.get("after_action", "Do nothing")
        self.after_action_var.set(action if action in AFTER_ACTIONS else "Do nothing")
        self.only_success_var.set(bool(data.get("only_if_success", True)))
        self.auto_fill_var.set(bool(data.get("auto_fill_queue", True)))
        self._metadata_prompt_dismissed = bool(data.get("metadata_prompt_dismissed", False))
        self._update_metadata_status()

    def _save_settings(self) -> None:
        data = {
            "keep_awake": bool(self.keep_awake_var.get()),
            "after_action": self.after_action_var.get(),
            "only_if_success": bool(self.only_success_var.get()),
            "auto_fill_queue": bool(self.auto_fill_var.get()),
            "metadata_prompt_dismissed": bool(self._metadata_prompt_dismissed),
        }
        try:
            SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------ metadata
    def _update_metadata_status(self) -> None:
        if not hasattr(self, "metadata_status"):
            return
        if self.cfg is None:
            self.metadata_status.set("")
            return
        key = load_tmdb_api_key(self.cfg)
        if key:
            source = tmdb_key_source(self.cfg)
            self.metadata_status.set(f"Metadata: TMDB + TVmaze ready ({source})")
        elif self.cfg.metadata.tvmaze_fallback:
            self.metadata_status.set("Metadata: TVmaze only (no TMDB key)")
        else:
            self.metadata_status.set("Metadata: not configured")

    def _maybe_prompt_metadata_setup(self) -> None:
        if self.cfg is None or load_tmdb_api_key(self.cfg):
            return
        if self._metadata_prompt_dismissed:
            return
        self._open_api_dialog(first_run=True)

    def _open_api_dialog(self, first_run: bool = False) -> bool:
        """Show API key setup + documentation. Returns True if a TMDB key was saved."""
        if self.cfg is None:
            return False
        existing = load_tmdb_api_key(self.cfg)
        dlg = tk.Toplevel(self.root)
        dlg.title(f"{APP_NAME} — API keys & help")
        dlg.configure(bg=BG)
        dlg.geometry("820x650")
        dlg.minsize(700, 560)
        try:
            dlg.transient(self.root)
            if ICON_ICO.exists():
                dlg.iconbitmap(str(ICON_ICO))
        except Exception:  # noqa: BLE001
            pass
        dlg.grab_set()
        result = {"saved": False}
        outer = ttk.Frame(dlg, style="TFrame", padding=18)
        outer.pack(fill="both", expand=True)
        tk.Label(outer, text="Online metadata & API keys", bg=BG, fg="#FFFFFF",
                 font=("Segoe UI", 16, "bold"), anchor="w").pack(fill="x")
        tk.Label(outer, text="BitVault can look up titles, years and overviews so you only "
                             "have to put the name of a movie or TV show in the source folder.",
                 bg=BG, fg=MUTED, font=("Segoe UI", 9), justify="left",
                 wraplength=760).pack(fill="x", pady=(4, 10))

        docs = tk.Text(outer, height=20, wrap="word", bg=BG_PANEL, fg=FG,
                       font=("Segoe UI", 9), relief="flat", padx=12, pady=10,
                       selectbackground="#164E63", insertbackground=CYAN)
        docs.pack(fill="both", expand=True)
        link_counter = {"n": 0}

        def insert_link(url: str, label: str | None = None) -> None:
            link_counter["n"] += 1
            tag = f"link{link_counter['n']}"
            docs.tag_configure(tag, foreground=CYAN, underline=True)
            docs.tag_bind(tag, "<Button-1>", lambda _e, u=url: webbrowser.open(u))
            docs.tag_bind(tag, "<Enter>", lambda _e: docs.configure(cursor="hand2"))
            docs.tag_bind(tag, "<Leave>", lambda _e: docs.configure(cursor=""))
            docs.insert("end", label or url, (tag,))

        docs.insert("end", "1. TV shows - TVmaze (no account or API key needed)\n")
        docs.insert("end", "   TV show lookups work immediately with the free TVmaze API.\n\n")
        docs.insert("end", "2. Movies & richer TV data - TMDB (free API key)\n")
        docs.insert("end", "   a. Create a free account: ")
        insert_link("https://www.themoviedb.org/signup")
        docs.insert("end", "\n   b. Open your API settings: ")
        insert_link("https://www.themoviedb.org/settings/api")
        docs.insert("end", "\n   c. Request an API key (choose Developer / personal use).\n")
        docs.insert("end", "      - Application Name: BitVault (or anything you like)\n")
        docs.insert("end", "      - Application URL: no website is needed. You can fill in your "
                           "GitHub repo ")
        insert_link("https://github.com/Urtrex/BitVault", "github.com/Urtrex/BitVault")
        docs.insert("end", "\n        or simply http://localhost - TMDB accepts this for personal use.\n")
        docs.insert("end", "      - Application Summary: e.g. 'Personal media library converter'.\n")
        docs.insert("end", "   d. Copy ONE of these two values:\n")
        docs.insert("end", "      - 'API Key (v3 auth)' (short key), or\n")
        docs.insert("end", "      - 'Read Access Token (v4 auth)' (longer token)\n")
        docs.insert("end", "      You do not need both. Paste whichever you copied into the same\n")
        docs.insert("end", "      field below. BitVault stores it in secrets.json and automatically\n")
        docs.insert("end", "      uses the right authentication method (no separate storage needed).\n")
        docs.insert("end", "   e. Paste it below and click 'Save & continue'. BitVault tests the\n")
        docs.insert("end", "      key immediately with TMDB and only saves it when it works.\n\n")
        docs.insert("end", "How BitVault uses the key\n")
        docs.insert("end", "   - New movie lookups need TMDB. TV shows use TMDB when a key is set,\n")
        docs.insert("end", "     otherwise TVmaze automatically.\n")
        docs.insert("end", "   - The key/token is stored only on this computer in secrets.json\n")
        docs.insert("end", "     (ignored by Git; it is never committed or uploaded).\n")
        docs.insert("end", "   - Results are cached locally in metadata_cache.db for 30 days.\n")
        docs.insert("end", "   - You can also set the environment variable BITVAULT_TMDB_API_KEY.\n\n")
        docs.insert("end", "Attribution: This product uses the TMDB API but is not endorsed or "
                           "certified by TMDB. TV data is provided by TVmaze.\n")
        docs.configure(state="disabled")

        key_frame = ttk.Frame(outer, style="TFrame")
        key_frame.pack(fill="x", pady=(12, 4))
        ttk.Label(key_frame, text="TMDB API key (v3) or read access token (v4):",
                  style="TLabel").pack(anchor="w")
        key_var = tk.StringVar(value=existing)
        entry_row = ttk.Frame(key_frame, style="TFrame")
        entry_row.pack(fill="x", pady=(4, 0))
        key_entry = ttk.Entry(entry_row, textvariable=key_var, show="•", width=66)
        key_entry.pack(side="left", fill="x", expand=True)
        show_var = tk.BooleanVar(value=False)

        def toggle_show() -> None:
            key_entry.configure(show="" if show_var.get() else "•")

        ttk.Checkbutton(entry_row, text="Show", variable=show_var,
                        command=toggle_show).pack(side="left", padx=(8, 0))
        status_var = tk.StringVar(value="")
        status_lbl = tk.Label(key_frame, textvariable=status_var, bg=BG, fg=MUTED,
                              font=("Segoe UI", 9), anchor="w", justify="left",
                              wraplength=760)
        status_lbl.pack(fill="x", pady=(6, 0))

        btns = ttk.Frame(outer, style="TFrame")
        btns.pack(fill="x", pady=(10, 0))

        def open_page() -> None:
            webbrowser.open("https://www.themoviedb.org/settings/api")

        def save_and_close() -> None:
            key = key_var.get().strip()
            if not key:
                save_tmdb_api_key(self.cfg.metadata.secrets_file, "")
                self.cfg.metadata.tmdb_api_key = ""
                self._metadata_prompt_dismissed = True
                self._save_settings()
                self._update_metadata_status()
                result["saved"] = False
                self._append_log("TMDB API key cleared. TV lookups can still use TVmaze.")
                dlg.destroy()
                return
            status_lbl.configure(fg=CYAN)
            status_var.set("Testing key with TMDB...")
            save_btn.configure(state="disabled")
            threading.Thread(target=self._test_key_worker, args=(dlg, key),
                             daemon=True).start()

        def tv_only() -> None:
            if not existing:
                self._metadata_prompt_dismissed = True
                self._save_settings()
                self._append_log("Continuing without a TMDB key: movie lookups disabled, "
                                 "TV lookups use TVmaze.")
            dlg.destroy()

        dlg._bv_key_var = key_var
        dlg._bv_status_var = status_var
        dlg._bv_status_lbl = status_lbl
        dlg._bv_result = result
        ttk.Button(btns, text="Open TMDB API settings", command=open_page).pack(side="left")
        ttk.Button(btns, text="TVmaze only (no key)", command=tv_only).pack(side="left", padx=(8, 0))
        save_btn = ttk.Button(btns, text="Save & test & continue", style="Accent.TButton",
                              command=save_and_close)
        save_btn.pack(side="right")
        dlg._bv_save_btn = save_btn
        dlg.protocol("WM_DELETE_WINDOW", tv_only)
        self.root.wait_window(dlg)
        return result["saved"]

    def _test_key_worker(self, dlg, key: str) -> None:
        try:
            ok, msg = test_tmdb_key(self.cfg, key)
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, str(exc)
        self.ui_queue.put(("api_test_ready", dlg, key, ok, msg))

    # ------------------------------------------------------- search index
    def _start_index_scan(self) -> None:
        if self.cfg is None:
            self.index_status.set("No configuration")
            return
        if self.index_loading:
            return
        self.index_loading = True
        self.results = []
        self.result_by_iid = {}
        for iid in self.results_tree.get_children():
            self.results_tree.delete(iid)
        self.index_status.set("Scanning library... (movies and TV shows)")
        threading.Thread(target=self._index_worker, daemon=True).start()

    def _index_worker(self) -> None:
        try:
            results: list[dict] = []
            for key, scfg in self.cfg.series.items():
                label = (f"Documentaries\\{scfg.show}" if scfg.destination == "docs"
                         else f"Series\\{scfg.show}")
                results.append({
                    "iid": f"series:{key}", "kind": "series", "key": key,
                    "type": "TV show", "source": key, "show": scfg.show,
                    "target": label,
                    "info": f"configured ({scfg.strategy})",
                    "resolved": True, "can_lookup": False,
                    "search": f"{key} {scfg.show} series tv show".lower(),
                    "sort": (0, scfg.show.lower()),
                })
            unconfigured = scan_unconfigured_series(self.cfg)
            unconfigured_names = {u["source_folder"].lower() for u in unconfigured}
            for u in unconfigured:
                results.append({
                    "iid": f"tvnew:{u['source_folder']}", "kind": "tvnew",
                    "source_folder": u["source_folder"],
                    "strategy": u["strategy"],
                    "max_episode": u["max_episode"],
                    "type": "TV show (new)", "source": u["display"],
                    "show": u["source_folder"],
                    "target": "look up title & year online",
                    "info": f"new TV show ({u['strategy']}, {u['max_episode']} episodes)",
                    "resolved": True, "can_lookup": True,
                    "search": f"{u['source_folder']} new tv show series".lower(),
                    "sort": (0, u["source_folder"].lower()),
                })
            movie_entries = scan_movie_entries(self.cfg)
            movies_root = self.cfg.paths.movies_dest
            for e in movie_entries:
                top_part = e.parts[0].lower() if e.parts else ""
                if top_part in unconfigured_names:
                    continue
                can_lookup = False
                if e.target is not None:
                    try:
                        target = str(e.target.target_path.relative_to(movies_root))
                    except ValueError:
                        target = str(e.target.target_path)
                    show = e.target.plex_folder.name
                    resolved = True
                    info = e.info
                else:
                    target = "-"
                    show = Path(e.display).stem
                    resolved = False
                    can_lookup = e.info in (
                        "no matching Plex folder found", "Plex folder has no video file")
                    info = ("new movie — title & year are looked up online"
                            if can_lookup else e.info)
                results.append({
                    "iid": f"movie:{e.entry_id}", "kind": "movie",
                    "movie_id": e.entry_id, "type": "Movie", "source": e.display,
                    "show": show, "target": target, "info": info,
                    "resolved": resolved, "can_lookup": can_lookup,
                    "search": f"{e.display} {show} {target} {e.info} movie film".lower(),
                    "sort": (1, e.display.lower()),
                })
            self.ui_queue.put(("index_ready", results))
        except Exception as exc:  # noqa: BLE001
            self.ui_queue.put(("index_error", str(exc)))

    def _refresh_results(self) -> None:
        if not hasattr(self, "results_tree"):
            return
        for iid in self.results_tree.get_children():
            self.results_tree.delete(iid)
        self.result_by_iid = {}
        tokens = self.search_var.get().lower().split() if hasattr(self, "search_var") else []
        filtered = [r for r in self.results if all(tok in r["search"] for tok in tokens)]
        filtered.sort(key=lambda r: r["sort"])
        for r in filtered[:500]:
            self.result_by_iid[r["iid"]] = r
            info = r["info"]
            tags = ()
            if r["kind"] == "movie" and not r["resolved"] and not r.get("can_lookup"):
                info = "⚠ " + info
                tags = ("warn",)
            self.results_tree.insert("", "end", iid=r["iid"], tags=tags,
                                     values=(r["type"], r["show"], r["source"],
                                             r["target"], info))
        if self.results:
            movies = len([r for r in self.results if r["kind"] == "movie"])
            shows = len([r for r in self.results if r["kind"] in ("series", "tvnew")])
            self.index_status.set(f"{movies} movies, {shows} TV shows — {len(filtered)} result(s)")

    def _add_selected_result(self) -> None:
        if self.cfg is None:
            messagebox.showerror("Configuration", self.cfg_error or "No configuration")
            return
        sel = self.results_tree.selection()
        if not sel:
            messagebox.showinfo("Add to queue", "First select a movie or TV show in the results list.")
            return
        res = self.result_by_iid.get(sel[0])
        if res is None:
            return
        kind = res["kind"]
        if kind == "movie" and not res.get("resolved") and not res.get("can_lookup"):
            if not self._map_unresolved_movie(res):
                return
        if kind == "tvnew" or (kind == "movie" and not res.get("resolved")):
            self._start_metadata_lookup(res)
            return
        mode = "dry-run" if self.mode_var.get().startswith("Preview") else "run"
        item = {
            "id": uuid.uuid4().hex,
            "kind": res["kind"],
            "mode": mode,
            "status": "waiting",
            "processed": 0,
            "total": None,
            "action": "",
            "source": res["source"],
            "show": res["show"],
        }
        if res["kind"] == "series":
            item["key"] = res["key"]
        else:
            item["movie_id"] = res["movie_id"]
        self.items.append(item)
        self._save_queue()
        self._refresh_tree()
        self._append_log(f"Added to queue: {res['type']} '{res['show']}' "
                         f"[{res['source']}] — {'dry-run' if mode == 'dry-run' else 'run'}")

    def _apply_movie_resolution(self, res: dict, entry) -> None:
        if self.cfg is None or entry is None or entry.target is None:
            return
        movies_root = self.cfg.paths.movies_dest
        try:
            target_rel = str(entry.target.target_path.relative_to(movies_root))
        except ValueError:
            target_rel = str(entry.target.target_path)
        res["resolved"] = True
        res["show"] = entry.target.plex_folder.name
        res["target"] = target_rel
        res["info"] = entry.info
        res["search"] = (
            f"{res.get('source', '')} {res.get('show', '')} {target_rel} "
            f"{entry.info} movie film").lower()

    def _filter_unmapped_plex_candidates(self, entry_id: str,
                                         candidates: list[Path]) -> list[Path]:
        if self.cfg is None:
            return candidates
        mappings = load_movie_mappings(self.cfg)
        own_key = normalize_entry_id(entry_id).casefold()
        used: set[str] = set()
        for key, value in mappings.items():
            if normalize_entry_id(key).casefold() == own_key:
                continue
            if not isinstance(value, dict):
                continue
            if str(value.get("mode") or "").strip().lower() not in ("replace", "file"):
                continue
            rel = str(value.get("plex_file") or "").strip().replace("\\", "/")
            if not rel:
                continue
            raw = Path(rel)
            if raw.is_absolute():
                target = raw
            else:
                parts = [part for part in rel.split("/") if part not in ("", ".")]
                target = self.cfg.paths.movies_dest.joinpath(*parts)
            used.add(str(target).casefold())
        return [path for path in candidates if str(path).casefold() not in used]

    def _map_unresolved_movie(self, res: dict) -> bool:
        """Let the user map an unresolved movie to one existing Plex file, or ignore it."""
        if self.cfg is None:
            return False
        entry_id = str(res.get("movie_id") or "")
        if not entry_id:
            return False
        candidates = find_movie_plex_files(self.cfg, entry_id)
        candidates = self._filter_unmapped_plex_candidates(entry_id, candidates)
        if not candidates:
            messagebox.showinfo(
                "Resolve movie mapping",
                f"No Plex video files were found for this movie:\n{res.get('source', '')}\n\n"
                f"{res.get('info', '')}")
            return False
        choice = self._choose_movie_plex_file(res, candidates)
        if choice is None:
            return False
        if choice == "__ignore__":
            set_movie_mapping(self.cfg, entry_id, "ignore")
            self._remove_movie_result(res)
            self._append_log(
                f"Ignored movie source (bonus/not a movie): {res.get('source', '')}")
            return False
        plex_file: Path = choice
        try:
            rel = plex_file.relative_to(self.cfg.paths.movies_dest).as_posix()
        except ValueError:
            rel = str(plex_file).replace("\\", "/")
        set_movie_mapping(self.cfg, entry_id, "replace", rel)
        entry = resolve_movie(self.cfg, entry_id)
        if entry is None or entry.target is None:
            detail = entry.info if entry is not None else "source not found"
            messagebox.showerror(
                "Resolve movie mapping",
                f"Could not resolve the movie after saving the mapping:\n{detail}")
            return False
        self._apply_movie_resolution(res, entry)
        self._refresh_results()
        self._append_log(
            f"Mapped movie '{res.get('source', '')}' to replace '{plex_file.name}' "
            f"(manual mapping saved).")
        return True

    def _remove_movie_result(self, res: dict, refresh: bool = True) -> None:
        iid = res.get("iid")
        self.results = [r for r in self.results if r.get("iid") != iid]
        self.result_by_iid.pop(iid, None)
        if refresh:
            self._refresh_results()

    def _choose_movie_plex_file(self, res: dict, candidates: list[Path],
                                step_text: str | None = None,
                                cancel_label: str = "Cancel"):
        dlg = tk.Toplevel(self.root)
        dlg.title(f"{APP_NAME} - Resolve movie mapping")
        dlg.configure(bg=BG)
        dlg.geometry("1000x560")
        dlg.minsize(820, 480)
        try:
            dlg.transient(self.root)
            if ICON_ICO.exists():
                dlg.iconbitmap(str(ICON_ICO))
        except Exception:  # noqa: BLE001
            pass
        dlg.grab_set()
        result: dict = {"choice": None}
        outer = ttk.Frame(dlg, style="TFrame", padding=16)
        outer.pack(fill="both", expand=True)
        if step_text:
            tk.Label(outer, text=step_text, bg=BG, fg=CYAN,
                     font=("Segoe UI", 10, "bold"), anchor="w",
                     justify="left", wraplength=940).pack(fill="x", pady=(0, 2))
        tk.Label(outer, text="Which existing Plex file belongs to this movie?",
                 bg=BG, fg="#FFFFFF", font=("Segoe UI", 14, "bold"),
                 anchor="w").pack(fill="x")
        tk.Label(outer,
                 text=("Source: " + str(res.get("source", ""))) + "\n" +
                      "Choose the file that should be replaced by the new MKV. "
                      "Other files in the folder stay untouched. Use 'Ignore / bonus' "
                      "for bonus discs or sources that are not a movie.",
                 bg=BG, fg=MUTED, font=("Segoe UI", 9), anchor="w",
                 justify="left", wraplength=940).pack(fill="x", pady=(4, 8))
        tk.Label(outer, text="Plex warning: " + str(res.get("info", "")),
                 bg=BG, fg=GOLD, font=("Segoe UI", 9), anchor="w",
                 justify="left", wraplength=940).pack(fill="x", pady=(0, 8))
        cols = ("file", "folder", "size", "path")
        tree = ttk.Treeview(outer, columns=cols, show="headings", height=10,
                            selectmode="browse")
        heads = {"file": "Existing Plex file", "folder": "Plex folder",
                 "size": "Size", "path": "Full path"}
        widths = {"file": 300, "folder": 210, "size": 80, "path": 330}
        for c in cols:
            tree.heading(c, text=heads[c])
            tree.column(c, width=widths[c], anchor="w", stretch=(c == "path"))
        tree.pack(fill="both", expand=True)
        by_iid: dict[str, Path] = {}
        for idx, path in enumerate(candidates):
            iid = str(idx)
            by_iid[iid] = path
            try:
                size = path.stat().st_size
                if size >= 1024 ** 3:
                    size_text = f"{size / (1024 ** 3):.2f} GB"
                else:
                    size_text = f"{size / (1024 ** 2):.0f} MB"
            except OSError:
                size_text = ""
            tree.insert("", "end", iid=iid,
                        values=(path.name, path.parent.name, size_text, str(path)))
        btns = ttk.Frame(outer, style="TFrame")
        btns.pack(fill="x", pady=(10, 0))

        def use_selected(_event=None) -> None:
            sel = tree.selection()
            if not sel:
                return
            chosen = by_iid.get(sel[0])
            if chosen is not None:
                result["choice"] = chosen
                dlg.destroy()

        def ignore_source() -> None:
            result["choice"] = "__ignore__"
            dlg.destroy()

        btn_cancel = ttk.Button(btns, text=cancel_label, command=dlg.destroy)
        btn_use = ttk.Button(btns, text="Use selected Plex file", style="Accent.TButton",
                             command=use_selected, state="disabled")
        btn_ignore = ttk.Button(btns, text="Ignore / bonus", command=ignore_source)
        btn_cancel.pack(side="right")
        btn_use.pack(side="right", padx=(0, 8))
        btn_ignore.pack(side="left")

        def update_use_state(_event=None) -> None:
            btn_use.configure(state="normal" if tree.selection() else "disabled")

        tree.bind("<<TreeviewSelect>>", update_use_state)
        tree.bind("<Double-1>", use_selected)
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        self.root.wait_window(dlg)
        return result["choice"]

    @staticmethod
    def _build_movie_queue_item(res: dict, mode: str) -> dict:
        return {
            "id": uuid.uuid4().hex,
            "kind": "movie",
            "movie_id": res["movie_id"],
            "mode": mode,
            "status": "waiting",
            "processed": 0,
            "total": None,
            "action": "",
            "source": res["source"],
            "show": res["show"],
        }

    def _append_movie_to_queue(self, res: dict, mode: str,
                               existing_movie_ids: set) -> bool:
        mid = res.get("movie_id")
        if not mid or mid in existing_movie_ids:
            return False
        self.items.append(self._build_movie_queue_item(res, mode))
        existing_movie_ids.add(mid)
        return True

    def _show_bulk_add_summary(self) -> None:
        state = getattr(self, "_bulk_flow_state", None)
        if not state:
            return
        mode_text = "dry-run" if state.get("mode") == "dry-run" else "run"
        mapped = int(state.get("mapped") or 0)
        ignored = int(state.get("ignored") or 0)
        skipped_queued = int(state.get("skipped_queued") or 0)
        skipped_existing_mkv = int(state.get("skipped_existing_mkv") or 0)
        lookup_skipped = int(state.get("lookup_skipped") or 0)
        unresolved = list(state.get("unresolved") or [])
        added = int(state.get("added") or 0)
        self._append_log(
            f"Add all movies finished: queued {added}, mapped {mapped}, ignored {ignored}, "
            f"already queued {skipped_queued}, already MKV {skipped_existing_mkv}, "
            f"new movies skipped {lookup_skipped}, unresolved {len(unresolved)}."
        )
        message = [f"Queued {added} movie(s) in {mode_text} mode."]
        if mapped:
            message.append(f"Mapped {mapped} movie(s) to an existing Plex file.")
        if ignored:
            message.append(f"Ignored {ignored} source(s) as bonus/not a movie.")
        if skipped_queued:
            message.append(f"Skipped {skipped_queued} movie(s): already in the queue.")
        if skipped_existing_mkv:
            message.append(
                f"Skipped {skipped_existing_mkv} movie(s): already present as MKV in Plex.")
        if lookup_skipped:
            message.append(
                f"Skipped {lookup_skipped} new movie(s) that were not matched.")
        if unresolved:
            message.append(
                f"Skipped {len(unresolved)} movie(s) without a usable Plex destination; "
                "see the live log for details.")
        if state.get("stopped"):
            message.append(
                "Stopped asking early. Click 'Add all movies' again to handle the "
                "remaining movies.")
        if added:
            message.append(
                "Review or reorder the queue, then click 'Start queue' when ready.")
        messagebox.showinfo("Add all movies", "\n".join(message))

    def _complete_bulk_lookup(self, *, added: bool,
                              stop_remaining: bool = False) -> None:
        if not getattr(self, "_bulk_lookup_active", False):
            return
        state = getattr(self, "_bulk_flow_state", None)
        if state is not None:
            if added:
                state["added"] = int(state.get("added") or 0) + 1
            else:
                state["lookup_skipped"] = int(state.get("lookup_skipped") or 0) + 1
        self._bulk_lookup_current = None
        self._bulk_lookup_completed = int(
            getattr(self, "_bulk_lookup_completed", 0) or 0) + 1
        if stop_remaining:
            if state is not None:
                state["lookup_skipped"] = int(
                    state.get("lookup_skipped") or 0) + len(self._bulk_lookup_queue)
                state["stopped"] = True
            self._bulk_lookup_queue.clear()
        if self._bulk_lookup_queue:
            res = self._bulk_lookup_queue.pop(0)
            self._bulk_lookup_current = res
            self._start_metadata_lookup(res)
            return
        self._bulk_lookup_active = False
        self._show_bulk_add_summary()

    def _add_all_movies(self) -> None:
        """Queue all movies, asking the user to resolve ambiguous sources along the way."""
        if self.cfg is None:
            messagebox.showerror("Configuration", self.cfg_error or "No configuration")
            return
        if self.index_loading:
            messagebox.showinfo(
                "Add all movies",
                "The library scan is still running. Wait until it has finished, then try again.")
            return
        if getattr(self, "_bulk_lookup_active", False):
            messagebox.showinfo(
                "Add all movies",
                "BitVault is still matching new movies. Finish or cancel that first.")
            return
        movie_results = [r for r in self.results if r.get("kind") == "movie"]
        if not movie_results:
            messagebox.showinfo(
                "Add all movies",
                "No movies were found in the latest library scan. Click Refresh to scan again.")
            return
        mode = "dry-run" if self.mode_var.get().startswith("Preview") else "run"
        existing_movie_ids = {
            it.get("movie_id") for it in self.items
            if it.get("kind") == "movie" and it.get("movie_id")
        }
        state: dict = {
            "mode": mode,
            "added": 0,
            "skipped_queued": 0,
            "skipped_existing_mkv": 0,
            "ignored": 0,
            "mapped": 0,
            "unresolved": [],
            "lookup_total": 0,
            "lookup_skipped": 0,
            "stopped": False,
        }
        self._bulk_flow_state = state
        mapping_items: list[dict] = []
        lookup_items: list[dict] = []
        for res in movie_results:
            mid = res.get("movie_id")
            if not res.get("resolved"):
                if res.get("can_lookup"):
                    if not mid or mid in existing_movie_ids:
                        state["skipped_queued"] += 1
                    else:
                        lookup_items.append(res)
                else:
                    mapping_items.append(res)
                continue
            if res.get("info") == "already exists as MKV in Plex":
                state["skipped_existing_mkv"] += 1
                continue
            if self._append_movie_to_queue(res, mode, existing_movie_ids):
                state["added"] += 1
            else:
                state["skipped_queued"] += 1

        # Ask one clear question per unresolved movie that has Plex candidate files.
        stopped = False
        mapping_changed_results = False
        total_map = len(mapping_items)
        for idx, res in enumerate(mapping_items, 1):
            entry_id = str(res.get("movie_id") or "")
            candidates = find_movie_plex_files(self.cfg, entry_id) if entry_id else []
            candidates = self._filter_unmapped_plex_candidates(entry_id, candidates)
            if not candidates:
                state["unresolved"].append(
                    f"{res.get('source', '')} ({res.get('info', '')})")
                continue
            step_text = (
                f"Movie {idx} of {total_map} - answer to add all movies to the queue.\n"
                f"{res.get('source', '')}"
            )
            choice = self._choose_movie_plex_file(
                res, candidates, step_text=step_text, cancel_label="Stop asking")
            if choice is None:
                stopped = True
                state["stopped"] = True
                break
            if choice == "__ignore__":
                set_movie_mapping(self.cfg, entry_id, "ignore")
                self._remove_movie_result(res, refresh=False)
                mapping_changed_results = True
                state["ignored"] += 1
                self._append_log(
                    f"Ignored movie source (bonus/not a movie): {res.get('source', '')}")
                continue
            plex_file: Path = choice
            try:
                rel = plex_file.relative_to(self.cfg.paths.movies_dest).as_posix()
            except ValueError:
                rel = str(plex_file).replace("\\", "/")
            set_movie_mapping(self.cfg, entry_id, "replace", rel)
            entry = resolve_movie(self.cfg, entry_id)
            if entry is None or entry.target is None:
                detail = entry.info if entry is not None else "source not found"
                state["unresolved"].append(
                    f"{res.get('source', '')} ({detail})")
                continue
            self._apply_movie_resolution(res, entry)
            mapping_changed_results = True
            state["mapped"] += 1
            self._append_log(
                f"Mapped movie '{res.get('source', '')}' to replace '{plex_file.name}' "
                f"(manual mapping saved).")
            if res.get("info") == "already exists as MKV in Plex":
                state["skipped_existing_mkv"] += 1
                continue
            if self._append_movie_to_queue(res, mode, existing_movie_ids):
                state["added"] += 1
            else:
                state["skipped_queued"] += 1

        if mapping_changed_results:
            self._refresh_results()
        if state["added"] or mapping_changed_results or state["ignored"]:
            self._save_queue()
            self._refresh_tree()
        for unresolved in state["unresolved"]:
            self._append_log(f"  Movie needs manual Plex match: {unresolved}")
        self._append_log(
            f"Add all movies: queued {state['added']} movie(s) "
            f"({'dry-run' if mode == 'dry-run' else 'run'}), "
            f"mapped {state['mapped']}, ignored {state['ignored']}, "
            f"skipped {state['skipped_queued']} already queued, "
            f"{state['skipped_existing_mkv']} already MKV in Plex, "
            f"{len(lookup_items)} new movie(s) to look up."
        )
        if stopped or not lookup_items:
            if stopped:
                state["lookup_skipped"] = int(state.get("lookup_skipped") or 0) + len(lookup_items)
            self._show_bulk_add_summary()
            return
        state["lookup_total"] = len(lookup_items)
        self._bulk_lookup_active = True
        self._bulk_lookup_total = len(lookup_items)
        self._bulk_lookup_completed = 0
        self._bulk_lookup_queue = list(lookup_items[1:])
        self._bulk_lookup_current = lookup_items[0]
        self._append_log(
            f"Add all movies: asking online metadata for {len(lookup_items)} new movie(s)...")
        self._start_metadata_lookup(lookup_items[0])

    def _start_all_shows(self) -> None:
        """Queue every configured TV show (if not already queued) and start the queue."""
        if self.cfg is None:
            messagebox.showerror("Configuration", self.cfg_error or "No configuration")
            return
        if self.lock_error:
            messagebox.showerror("Already running", self.lock_error)
            return
        if self.running:
            return
        mode = "dry-run" if self.mode_var.get().startswith("Preview") else "run"
        added = 0
        skipped = 0
        for key, scfg in self.cfg.series.items():
            already = any(
                it.get("kind") == "series" and it.get("key") == key
                and it.get("status") in ("waiting", "running", "stopped")
                for it in self.items)
            if already:
                skipped += 1
                continue
            item = {
                "id": uuid.uuid4().hex, "kind": "series", "key": key,
                "mode": mode, "status": "waiting", "processed": 0, "total": None,
                "action": "", "source": key, "show": scfg.show,
            }
            self.items.append(item)
            added += 1
        self._save_queue()
        self._refresh_tree()
        self._append_log(f"Start all shows: queued {added} show(s), skipped {skipped} already queued "
                         f"({'dry-run' if mode == 'dry-run' else 'run'}).")
        if any(it.get("status") == "waiting" for it in self.items):
            self._start_queue()
        else:
            messagebox.showinfo("Start all shows", "All configured shows are already queued or done.")

    # ------------------------------------------------------- series manager
    def _open_series_manager(self) -> None:
        if self.cfg is None:
            messagebox.showerror("Configuration", self.cfg_error or "No configuration")
            return
        existing = getattr(self, "_manager_dlg", None)
        try:
            if existing is not None and existing.winfo_exists():
                existing.lift()
                return
        except Exception:  # noqa: BLE001
            pass
        dlg = tk.Toplevel(self.root)
        self._manager_dlg = dlg
        dlg.title("Series manager")
        dlg.geometry("1080x720")
        dlg.configure(bg=BG)
        outer = ttk.Frame(dlg, style="TFrame", padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Series manager", style="Header.TLabel").pack(anchor="w")
        ttk.Label(outer,
                  text="Detect new source folders, review the proposed configuration and "
                       "append it to config.toml.",
                  style="SubHeader.TLabel").pack(anchor="w", pady=(2, 8))
        top = ttk.Frame(outer, style="TFrame")
        top.pack(fill="x")
        refresh_btn = ttk.Button(top, text="Refresh list",
                                 command=lambda: self._series_load_candidates(dlg))
        refresh_btn.pack(side="left")
        status_var = tk.StringVar(value="Scanning source folders...")
        ttk.Label(top, textvariable=status_var,
                  style="SubHeader.TLabel").pack(side="left", padx=(10, 0))
        dlg._bv_status_var = status_var
        dlg._bv_refresh_btn = refresh_btn

        tf = ttk.Frame(outer, style="TFrame")
        tf.pack(fill="x", pady=(8, 6))
        cols = ("folder", "layout", "plex")
        tree = ttk.Treeview(tf, columns=cols, show="headings", height=5,
                            selectmode="browse")
        for c, title, w in (("folder", "Source folder", 380),
                            ("layout", "Detected layout", 250),
                            ("plex", "Existing Plex show", 260)):
            tree.heading(c, text=title)
            tree.column(c, width=w, anchor="w", stretch=(c == "folder"))
        tree.pack(side="left", fill="x", expand=True)
        sb = ttk.Scrollbar(tf, orient="vertical", command=tree.yview)
        sb.pack(side="right", fill="y")
        tree.configure(yscrollcommand=sb.set)
        dlg._bv_tree = tree
        dlg._bv_candidates = {}
        dlg._bv_proposal = None
        dlg._bv_request_id = 0

        form = ttk.LabelFrame(outer, text="Proposal (editable)", padding=10)
        form.pack(fill="both", expand=True, pady=(6, 0))
        fvars: dict[str, tk.StringVar] = {}
        dlg._bv_form = fvars
        for key, default in (
                ("show", ""), ("strategy", "files_cumulative"),
                ("min_episode_minutes", "15"), ("max_episode_minutes", "65"),
                ("typical_episode_minutes", "0"), ("skip_disc_labels", ""),
                ("season_lengths", "")):
            fvars[key] = tk.StringVar(value=default)
        grid = ttk.Frame(form, style="Panel.TFrame")
        grid.pack(fill="x")
        ttk.Label(grid, text="Show name:", style="Panel.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Entry(grid, textvariable=fvars["show"], width=42).grid(
            row=0, column=1, columnspan=3, sticky="w", padx=(4, 12), pady=3)
        ttk.Label(grid, text="Strategy:", style="Panel.TLabel").grid(row=0, column=4, sticky="w")
        ttk.Combobox(grid, textvariable=fvars["strategy"], state="readonly", width=20,
                     values=["disc_cumulative", "files_cumulative", "disc_auto"]).grid(
            row=0, column=5, sticky="w", padx=(4, 0), pady=3)
        ttk.Label(grid, text="Min episode min:", style="Panel.TLabel").grid(row=1, column=0, sticky="w")
        ttk.Entry(grid, textvariable=fvars["min_episode_minutes"], width=8).grid(
            row=1, column=1, sticky="w", padx=(4, 12), pady=3)
        ttk.Label(grid, text="Max episode min:", style="Panel.TLabel").grid(row=1, column=2, sticky="w")
        ttk.Entry(grid, textvariable=fvars["max_episode_minutes"], width=8).grid(
            row=1, column=3, sticky="w", padx=(4, 12), pady=3)
        ttk.Label(grid, text="Typical episode min:", style="Panel.TLabel").grid(row=1, column=4, sticky="w")
        ttk.Entry(grid, textvariable=fvars["typical_episode_minutes"], width=10).grid(
            row=1, column=5, sticky="w", padx=(4, 0), pady=3)
        ttk.Label(grid, text="Skip disc labels (comma):", style="Panel.TLabel").grid(row=2, column=0, sticky="w")
        ttk.Entry(grid, textvariable=fvars["skip_disc_labels"], width=28).grid(
            row=2, column=1, columnspan=2, sticky="w", padx=(4, 12), pady=3)
        ttk.Label(grid, text="Season lengths (comma):", style="Panel.TLabel").grid(row=2, column=3, columnspan=2, sticky="w")
        ttk.Entry(grid, textvariable=fvars["season_lengths"], width=20).grid(
            row=2, column=5, sticky="w", padx=(4, 0), pady=3)
        bools = [("backup_existing", "Backup existing", True),
                 ("prefer_surround_audio", "Prefer surround audio", False),
                 ("match_by_duration", "Match by duration", False),
                 ("use_disc_label_counts", "Use disc label counts", False),
                 ("metadata_mapping", "Metadata mapping", True)]
        dlg._bv_bool_vars = {}
        checks = ttk.Frame(form, style="Panel.TFrame")
        checks.pack(fill="x", pady=(6, 0))
        for key, label, default in bools:
            var = tk.BooleanVar(value=default)
            dlg._bv_bool_vars[key] = var
            ttk.Checkbutton(checks, text=label, variable=var).pack(side="left", padx=(0, 12))
        notes = tk.Text(form, height=5, wrap="word", bg=BG_INPUT, fg=FG,
                        font=("Segoe UI", 9), relief="flat", padx=8, pady=6,
                        state="disabled")
        notes.pack(fill="both", expand=True, pady=(8, 0))
        dlg._bv_notes = notes

        btns = ttk.Frame(outer, style="TFrame")
        btns.pack(fill="x", pady=(10, 0))
        save_btn = ttk.Button(btns, text="Save to config.toml", style="Accent.TButton",
                              command=lambda: self._series_save(dlg), state="disabled")
        save_btn.pack(side="left")
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")
        dlg._bv_save_btn = save_btn
        tree.bind("<<TreeviewSelect>>", lambda _e: self._series_on_select(dlg))
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        self._series_load_candidates(dlg)

    def _series_load_candidates(self, dlg) -> None:
        if self.cfg is None:
            return
        try:
            if not dlg.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        dlg._bv_status_var.set("Scanning source folders...")
        dlg._bv_refresh_btn.configure(state="disabled")

        def worker():
            try:
                found = discover_source_shows(self.cfg)
                self.ui_queue.put(("series_discovery_ready", dlg, found, None))
            except Exception as exc:  # noqa: BLE001
                self.ui_queue.put(("series_discovery_ready", dlg, [], str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _handle_series_discovery(self, dlg, found: list, error: str | None) -> None:
        try:
            if not dlg.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        dlg._bv_refresh_btn.configure(state="normal")
        tree = dlg._bv_tree
        for iid in tree.get_children():
            tree.delete(iid)
        dlg._bv_candidates = {}
        if error:
            dlg._bv_status_var.set(f"Error: {error}")
            return
        for idx, item in enumerate(found):
            iid = str(idx)
            dlg._bv_candidates[iid] = item
            layout = (f"{item.get('quick_strategy')} · {item.get('media_count')} media"
                      + (f" · max ep {item.get('max_episode')}"
                         if item.get("max_episode") else ""))
            tree.insert("", "end", iid=iid, values=(
                item.get("source_folder", ""), layout,
                item.get("existing_show") or "-"))
        if found:
            dlg._bv_status_var.set(f"{len(found)} new source folder(s) detected. "
                                   f"Select one to analyze.")
        else:
            dlg._bv_status_var.set("No new TV-like source folders detected.")

    def _series_on_select(self, dlg) -> None:
        if self.cfg is None:
            return
        sel = dlg._bv_tree.selection()
        if not sel:
            return
        cand = dlg._bv_candidates.get(sel[0])
        if cand is None:
            return
        folder = cand["source_folder"]
        dlg._bv_request_id += 1
        rid = dlg._bv_request_id
        dlg._bv_save_btn.configure(state="disabled")
        dlg._bv_status_var.set(f"Analyzing '{folder}' (sample scan in progress)...")

        def worker():
            try:
                proposal = propose_series_config(
                    self.cfg, folder, self.hb, self.ffprobe)
                self.ui_queue.put(("series_proposal_ready", dlg, folder, rid, proposal, None))
            except Exception as exc:  # noqa: BLE001
                self.ui_queue.put(("series_proposal_ready", dlg, folder, rid, None, str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _handle_series_proposal(self, dlg, folder: str, rid: int,
                                proposal: dict | None, error: str | None) -> None:
        try:
            if not dlg.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        if rid != dlg._bv_request_id:
            return
        if error:
            dlg._bv_status_var.set(f"Error analyzing '{folder}': {error}")
            return
        if not proposal:
            return
        dlg._bv_proposal = proposal
        f = dlg._bv_form
        f["show"].set(str(proposal.get("show") or folder))
        f["strategy"].set(str(proposal.get("strategy") or "files_cumulative"))
        f["min_episode_minutes"].set(f"{float(proposal.get('min_episode_minutes', 15)):g}")
        f["max_episode_minutes"].set(f"{float(proposal.get('max_episode_minutes', 65)):g}")
        f["typical_episode_minutes"].set(
            f"{float(proposal.get('typical_episode_minutes', 0) or 0):g}")
        f["skip_disc_labels"].set(", ".join(proposal.get("skip_disc_labels") or []))
        f["season_lengths"].set(", ".join(str(x) for x in proposal.get("season_lengths") or []))
        for key, var in dlg._bv_bool_vars.items():
            var.set(bool(proposal.get(key, False)))
        notes = dlg._bv_notes
        notes.configure(state="normal")
        notes.delete("1.0", "end")
        notes.insert("end", "\n".join(proposal.get("notes") or []))
        notes.configure(state="disabled")
        dlg._bv_status_var.set(f"Proposal ready for '{folder}'. Review and save.")
        dlg._bv_save_btn.configure(state="normal")

    def _series_save(self, dlg) -> None:
        if self.cfg is None:
            return
        sel = dlg._bv_tree.selection()
        if not sel:
            messagebox.showinfo("Series manager", "Select a source folder first.",
                                parent=dlg)
            return
        cand = dlg._bv_candidates.get(sel[0])
        if cand is None:
            return
        folder = cand["source_folder"]
        f = dlg._bv_form
        try:
            show = f["show"].get().strip()
            if not show:
                raise ValueError("Show name cannot be empty.")
            strategy = f["strategy"].get().strip()
            if strategy not in ("disc_cumulative", "files_cumulative", "disc_auto"):
                raise ValueError("Invalid strategy.")
            min_ep = float(f["min_episode_minutes"].get().strip())
            max_ep = float(f["max_episode_minutes"].get().strip())
            typical = float(f["typical_episode_minutes"].get().strip() or "0")
            if min_ep <= 0 or max_ep < min_ep or typical < 0:
                raise ValueError("Invalid min/max/typical episode minutes.")
            labels = [x.strip() for x in f["skip_disc_labels"].get().split(",")
                      if x.strip()]
            raw_lengths = re.split(r"[,\s]+", f["season_lengths"].get().strip())
            lengths = [int(x) for x in raw_lengths if x]
            if any(x < 1 for x in lengths):
                raise ValueError("Season lengths must be positive integers.")
            proposal = {
                "show": show, "strategy": strategy,
                "min_episode_minutes": min_ep, "max_episode_minutes": max_ep,
                "typical_episode_minutes": typical,
                "skip_disc_labels": labels, "season_lengths": lengths,
            }
            for key, var in dlg._bv_bool_vars.items():
                proposal[key] = bool(var.get())
            append_series_config(self.cfg, folder, proposal)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Save series", str(exc), parent=dlg)
            return
        try:
            self.cfg = load_config(CONFIG_PATH)
        except Exception as exc:  # noqa: BLE001
            self._append_log(f"Saved config.toml but reload failed: {exc}")
        self._append_log(f"Series added to config.toml: '{folder}' -> '{show}' ({strategy}).")
        dlg._bv_status_var.set(f"Saved '{folder}' to config.toml.")
        dlg._bv_save_btn.configure(state="disabled")
        self._start_index_scan()
        self._series_load_candidates(dlg)

    # ------------------------------------------------------- plex renames
    def _open_plex_rename_dialog(self) -> None:
        if self.cfg is None:
            messagebox.showerror("Configuration", self.cfg_error or "No configuration")
            return
        existing = getattr(self, "_plex_rename_dlg", None)
        try:
            if existing is not None and existing.winfo_exists():
                existing.lift()
                return
        except Exception:  # noqa: BLE001
            pass
        dlg = tk.Toplevel(self.root)
        self._plex_rename_dlg = dlg
        dlg.title("Plex name corrections")
        dlg.geometry("1100x620")
        dlg.configure(bg=BG)
        outer = ttk.Frame(dlg, style="TFrame", padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Plex name corrections (dry-run preview)",
                  style="Header.TLabel").pack(anchor="w")
        ttk.Label(outer,
                  text="Uses TMDB/TVmaze metadata to propose corrected movie/series names "
                       "and episode titles. Nothing is renamed until you click Apply selected; "
                       "a JSON manifest is saved in rename_logs/.",
                  style="SubHeader.TLabel").pack(anchor="w", pady=(2, 8))
        status_var = tk.StringVar(value="Building preview (metadata lookups are cached)...")
        ttk.Label(outer, textvariable=status_var, style="SubHeader.TLabel").pack(
            anchor="w", pady=(0, 6))
        tf = ttk.Frame(outer, style="TFrame")
        tf.pack(fill="both", expand=True)
        cols = ("kind", "group", "old", "new", "note")
        tree = ttk.Treeview(tf, columns=cols, show="headings", selectmode="extended")
        for c, title, w in (("kind", "Type", 95), ("group", "Show/Title", 150),
                            ("old", "Current name", 250), ("new", "Proposed name", 320),
                            ("note", "Note", 220)):
            tree.heading(c, text=title)
            tree.column(c, width=w, anchor="w", stretch=(c in ("old", "new", "note")))
        tree.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(tf, orient="vertical", command=tree.yview)
        sb.pack(side="right", fill="y")
        tree.configure(yscrollcommand=sb.set)
        dlg._bv_tree = tree
        dlg._bv_status_var = status_var
        dlg._bv_by_iid = {}
        btns = ttk.Frame(outer, style="TFrame")
        btns.pack(fill="x", pady=(10, 0))
        ttk.Button(btns, text="Rebuild preview", style="Accent.TButton",
                   command=lambda: self._plex_rename_build_async(dlg)).pack(side="left")
        apply_btn = ttk.Button(btns, text="Apply selected",
                               command=lambda: self._plex_rename_apply(dlg),
                               state="disabled")
        apply_btn.pack(side="left", padx=(8, 0))
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")
        dlg._bv_apply_btn = apply_btn
        tree.bind("<<TreeviewSelect>>", lambda _e: apply_btn.configure(
            state="normal" if tree.selection() else "disabled"))
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        self._plex_rename_build_async(dlg)

    def _plex_rename_build_async(self, dlg) -> None:
        if self.cfg is None:
            return
        tree = dlg._bv_tree
        for iid in tree.get_children():
            tree.delete(iid)
        dlg._bv_by_iid = {}
        dlg._bv_apply_btn.configure(state="disabled")
        dlg._bv_status_var.set("Building preview (metadata lookups are cached)...")

        def worker():
            try:
                rows = build_rename_preview(self.cfg)
                self.ui_queue.put(("plex_renames_ready", dlg, rows, None))
            except Exception as exc:  # noqa: BLE001
                self.ui_queue.put(("plex_renames_ready", dlg, [], str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _handle_plex_renames_ready(self, dlg, rows, error) -> None:
        try:
            if not dlg.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        tree = dlg._bv_tree
        for iid in tree.get_children():
            tree.delete(iid)
        dlg._bv_by_iid = {}
        if error:
            dlg._bv_status_var.set(f"Error: {error}")
            return
        for idx, row in enumerate(rows):
            iid = str(idx)
            dlg._bv_by_iid[iid] = row
            tree.insert("", "end", iid=iid, values=(
                row.get("kind", ""), row.get("group", ""),
                Path(row.get("old", "")).name,
                Path(row.get("new", "")).name + (
                    "  (folder + file)" if row.get("kind") == "movie" else ""),
                row.get("note", "")))
        dlg._bv_status_var.set(f"{len(rows)} proposed rename(s). Select rows and click "
                               f"Apply selected (a manifest is saved).")

    def _plex_rename_apply(self, dlg) -> None:
        if self.cfg is None:
            return
        selected = [dlg._bv_by_iid[s] for s in dlg._bv_tree.selection()
                    if s in dlg._bv_by_iid]
        if not selected:
            return
        if not messagebox.askyesno(
                "Apply selected renames",
                f"Rename {len(selected)} selected item(s)? A JSON manifest will be saved.",
                parent=dlg):
            return
        manifest = apply_rename_entries(self.cfg, selected, log=self._append_log)
        if manifest:
            self._append_log(f"Rename manifest saved: {manifest}")
        dlg._bv_status_var.set(f"Applied {len(selected)} rename(s). Manifest: {manifest}")
        self._plex_rename_build_async(dlg)

    # ------------------------------------------------------- preflight
    def _startup_key_test_worker(self) -> None:
        if self.cfg is None:
            return
        key = load_tmdb_api_key(self.cfg)
        if not key:
            return
        try:
            ok, msg = test_tmdb_key(self.cfg, key)
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, str(exc)
        self.ui_queue.put(("startup_key_test", ok, msg, tmdb_key_source(self.cfg)))

    def _startup_validation_worker(self) -> None:
        if self.cfg is None:
            return
        try:
            checks = run_preflight(
                self.cfg, self.hb, self.ffprobe, test_writes=False,
                lock_held=bool(self.instance_lock and self.instance_lock.acquired))
            self.ui_queue.put(("startup_preflight", checks))
        except Exception as exc:  # noqa: BLE001
            self.ui_queue.put(("startup_preflight", [
                type("C", (), {"name": "Startup validation", "status": "error",
                               "detail": str(exc)})()]))

    def _open_preflight_dialog(self) -> None:
        if self.cfg is None:
            messagebox.showerror("Configuration", self.cfg_error or "No configuration")
            return
        existing = getattr(self, "_preflight_dlg", None)
        try:
            if existing is not None and existing.winfo_exists():
                existing.lift()
                return
        except Exception:  # noqa: BLE001
            pass
        dlg = tk.Toplevel(self.root)
        self._preflight_dlg = dlg
        dlg.title("Preflight check")
        dlg.geometry("980x560")
        dlg.configure(bg=BG)
        outer = ttk.Frame(dlg, style="TFrame", padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Preflight check", style="Header.TLabel").pack(anchor="w")
        ttk.Label(outer,
                  text="Checks paths, write permissions (temporary test file), free space, "
                       "tools, encoders and the single-instance lock.",
                  style="SubHeader.TLabel").pack(anchor="w", pady=(2, 8))
        status_var = tk.StringVar(value="Running checks...")
        ttk.Label(outer, textvariable=status_var,
                  style="SubHeader.TLabel").pack(anchor="w", pady=(0, 6))
        table = ttk.Frame(outer, style="TFrame")
        table.pack(fill="both", expand=True)
        cols = ("check", "status", "detail")
        tree = ttk.Treeview(table, columns=cols, show="headings", selectmode="browse")
        heads = {"check": "Check", "status": "Status", "detail": "Details"}
        widths = {"check": 210, "status": 80, "detail": 650}
        for c in cols:
            tree.heading(c, text=heads[c])
            tree.column(c, width=widths[c], anchor="w", stretch=(c == "detail"))
        tree.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(table, orient="vertical", command=tree.yview)
        sb.pack(side="right", fill="y")
        tree.configure(yscrollcommand=sb.set)
        tree.tag_configure("error", foreground=RED)
        tree.tag_configure("warn", foreground=GOLD)
        tree.tag_configure("ok", foreground=GREEN)
        dlg._bv_tree = tree
        dlg._bv_status_var = status_var
        btns = ttk.Frame(outer, style="TFrame")
        btns.pack(fill="x", pady=(10, 0))
        ttk.Button(btns, text="Run again", style="Accent.TButton",
                   command=lambda: self._preflight_run_async(dlg)).pack(side="left")
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        self._preflight_run_async(dlg)

    def _preflight_run_async(self, dlg) -> None:
        if self.cfg is None:
            return
        try:
            if not dlg.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        tree = dlg._bv_tree
        for iid in tree.get_children():
            tree.delete(iid)
        dlg._bv_status_var.set("Running checks (including temporary write tests)...")

        def worker():
            try:
                checks = run_preflight(
                    self.cfg, self.hb, self.ffprobe, test_writes=True,
                    lock_held=bool(self.instance_lock and self.instance_lock.acquired))
                self.ui_queue.put(("preflight_ready", dlg, checks, None))
            except Exception as exc:  # noqa: BLE001
                self.ui_queue.put(("preflight_ready", dlg, [], str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _handle_preflight_ready(self, dlg, checks, error: str | None) -> None:
        try:
            if not dlg.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        tree = dlg._bv_tree
        for iid in tree.get_children():
            tree.delete(iid)
        if error:
            dlg._bv_status_var.set(f"Error: {error}")
            return
        ok = warn = err = 0
        for idx, chk in enumerate(checks):
            status = getattr(chk, "status", "error")
            if status == "ok":
                ok += 1
            elif status == "warn":
                warn += 1
            else:
                err += 1
            tree.insert("", "end", iid=str(idx), tags=(status,), values=(
                getattr(chk, "name", ""), status.upper(),
                getattr(chk, "detail", "")))
        dlg._bv_status_var.set(f"{ok} OK, {warn} warning(s), {err} error(s)")

    # ------------------------------------------------------- mapping preview
    def _open_mapping_preview(self) -> None:
        if self.cfg is None:
            messagebox.showerror("Configuration", self.cfg_error or "No configuration")
            return
        if not self.cfg.series:
            messagebox.showinfo("Mapping preview", "No configured TV shows found in config.toml.")
            return
        existing = getattr(self, "_preview_dlg", None)
        try:
            if existing is not None and existing.winfo_exists():
                existing.lift()
                return
        except Exception:  # noqa: BLE001
            pass

        dlg = tk.Toplevel(self.root)
        self._preview_dlg = dlg
        dlg.title("Mapping preview")
        dlg.geometry("1120x680")
        dlg.configure(bg=BG)
        outer = ttk.Frame(dlg, style="TFrame", padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Mapping preview (dry-run)",
                  style="Header.TLabel").pack(anchor="w")
        ttk.Label(outer,
                  text="Shows how each disc/title would be mapped. Nothing is encoded or "
                       "changed. Overrides are stored locally in mapping_overrides.json.",
                  style="SubHeader.TLabel").pack(anchor="w", pady=(2, 8))

        top = ttk.Frame(outer, style="TFrame")
        top.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="Show:", style="TLabel").pack(side="left")
        show_keys = list(self.cfg.series.keys())
        show_var = tk.StringVar(value=show_keys[0])
        combo = ttk.Combobox(top, textvariable=show_var, state="readonly", width=38,
                             values=show_keys)
        combo.pack(side="left", padx=(6, 8))
        status_var = tk.StringVar(value="Select a show and click Build preview.")
        ttk.Label(top, textvariable=status_var, style="SubHeader.TLabel").pack(
            side="left", padx=(8, 0))

        table_frame = ttk.Frame(outer, style="TFrame")
        table_frame.pack(fill="both", expand=True)
        cols = ("disc", "title", "duration", "target", "action", "note")
        tree = ttk.Treeview(table_frame, columns=cols, show="headings",
                            selectmode="browse")
        heads = {"disc": "Disc", "title": "Title", "duration": "Duration",
                 "target": "Target", "action": "Action", "note": "Note"}
        widths = {"disc": 185, "title": 55, "duration": 65, "target": 255,
                  "action": 85, "note": 360}
        for c in cols:
            tree.heading(c, text=heads[c])
            tree.column(c, width=widths[c], anchor="w",
                        stretch=(c in ("disc", "target", "note")))
        tree.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(table_frame, orient="vertical", command=tree.yview)
        sb.pack(side="right", fill="y")
        tree.configure(yscrollcommand=sb.set)

        dlg._bv_show_var = show_var
        dlg._bv_combo = combo
        dlg._bv_status_var = status_var
        dlg._bv_tree = tree
        dlg._bv_rows = []
        dlg._bv_by_iid = {}
        dlg._bv_loading = False

        btns = ttk.Frame(outer, style="TFrame")
        btns.pack(fill="x", pady=(10, 0))
        build_btn = ttk.Button(btns, text="Build preview", style="Accent.TButton",
                               command=lambda: self._preview_rebuild(dlg))
        build_btn.pack(side="left")
        ttk.Button(btns, text="Skip selected title",
                   command=lambda: self._preview_set_override(dlg, "skip")).pack(
            side="left", padx=(8, 0))
        ttk.Button(btns, text="Assign selected to episode...",
                   command=lambda: self._preview_assign_selected(dlg)).pack(
            side="left", padx=(8, 0))
        ttk.Button(btns, text="Clear override",
                   command=lambda: self._preview_clear_override(dlg)).pack(
            side="left", padx=(8, 0))
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")
        dlg._bv_build_btn = build_btn

        def on_show_change(_event=None):
            self._preview_rebuild(dlg)

        combo.bind("<<ComboboxSelected>>", on_show_change)
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        self._preview_rebuild(dlg)

    def _preview_rebuild(self, dlg) -> None:
        if self.cfg is None:
            return
        try:
            if not dlg.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        key = dlg._bv_show_var.get()
        scfg = self.cfg.series.get(key)
        if scfg is None:
            return
        tree = dlg._bv_tree
        for iid in tree.get_children():
            tree.delete(iid)
        dlg._bv_rows = []
        dlg._bv_by_iid = {}
        dlg._bv_loading = True
        dlg._bv_status_var.set("Building preview (scan cache is used where possible)...")
        try:
            dlg._bv_build_btn.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

        def worker():
            try:
                result = build_series_preview(self.cfg, scfg, self.hb, self.ffprobe)
                self.ui_queue.put(("preview_ready", dlg, key, result, None))
            except Exception as exc:  # noqa: BLE001
                self.ui_queue.put(("preview_ready", dlg, key, None, str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _handle_preview_ready(self, dlg, key: str, result: dict | None,
                              error: str | None) -> None:
        try:
            if not dlg.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        if dlg._bv_show_var.get() != key:
            return
        dlg._bv_loading = False
        try:
            dlg._bv_build_btn.configure(state="normal")
        except Exception:  # noqa: BLE001
            pass
        tree = dlg._bv_tree
        for iid in tree.get_children():
            tree.delete(iid)
        dlg._bv_rows = []
        dlg._bv_by_iid = {}
        if error:
            dlg._bv_status_var.set(f"Error: {error}")
            self._append_log(f"Mapping preview failed for '{key}': {error}")
            return
        rows = list((result or {}).get("rows") or [])
        dlg._bv_rows = rows
        for idx, row in enumerate(rows):
            iid = str(idx)
            dlg._bv_by_iid[iid] = row
            dur = float(row.get("duration") or 0.0)
            dur_text = f"{int(dur // 60):02d}:{int(dur % 60):02d}" if dur > 0 else ""
            target = Path(row.get("target") or "").name if row.get("target") else ""
            tree.insert("", "end", iid=iid, values=(
                row.get("disc") or "-", row.get("key") or "-", dur_text,
                target, row.get("action") or "", row.get("note") or ""))
        msg = (result or {}).get("message") or ""
        dlg._bv_status_var.set(f"{msg}  Rows: {len(rows)}")

    def _preview_selected_row(self, dlg) -> dict | None:
        sel = dlg._bv_tree.selection()
        if not sel:
            messagebox.showinfo("Mapping preview", "Select a title row first.", parent=dlg)
            return None
        row = dlg._bv_by_iid.get(sel[0])
        if row is None or not row.get("key") or not row.get("disc"):
            messagebox.showinfo("Mapping preview",
                                "This row has no title/disc to override.", parent=dlg)
            return None
        return row

    def _preview_set_override(self, dlg, value: str) -> None:
        if self.cfg is None:
            return
        row = self._preview_selected_row(dlg)
        if row is None:
            return
        show_key = dlg._bv_show_var.get()
        overrides = load_overrides(self.cfg)
        overrides.setdefault(show_key, {}).setdefault(row["disc"], {})[row["key"]] = value
        save_overrides(self.cfg, overrides)
        self._append_log(f"Mapping override saved: {show_key} / {row['disc']} / "
                         f"title {row['key']} -> {value}")
        self._preview_rebuild(dlg)

    def _preview_assign_selected(self, dlg) -> None:
        if self.cfg is None:
            return
        row = self._preview_selected_row(dlg)
        if row is None:
            return
        value = simpledialog.askstring(
            "Assign to episode",
            "Target episode (e.g. S01E02 or S01E02-E03):",
            initialvalue=f"S{int(row.get('season') or 1):02d}E{int(row.get('ep_start') or 1):02d}",
            parent=dlg)
        if value is None:
            return
        value = value.strip()
        if parse_assignment(value) is None:
            messagebox.showerror("Assign to episode",
                                 "Use a valid target such as S01E02 or S01E02-E03.",
                                 parent=dlg)
            return
        self._preview_set_override(dlg, value)

    def _preview_clear_override(self, dlg) -> None:
        if self.cfg is None:
            return
        row = self._preview_selected_row(dlg)
        if row is None:
            return
        show_key = dlg._bv_show_var.get()
        overrides = load_overrides(self.cfg)
        discard_override(self.cfg, overrides, show_key, row["disc"], row["key"])
        self._append_log(f"Mapping override cleared: {show_key} / {row['disc']} / "
                         f"title {row['key']}")
        self._preview_rebuild(dlg)

    # ------------------------------------------------------- metadata lookup
    def _start_metadata_lookup(self, res: dict) -> None:
        if self.cfg is None:
            return
        if res["iid"] in self._metadata_inflight:
            return
        self._metadata_inflight.add(res["iid"])
        self._append_log(f"Looking up metadata online for '{res['show']}'...")
        threading.Thread(target=self._metadata_lookup_worker, args=(res,), daemon=True).start()

    def _metadata_lookup_worker(self, res: dict) -> None:
        client = None
        kind = res["kind"]
        try:
            client = MetadataClient(self.cfg)
            if kind == "movie":
                parts = res["movie_id"].split("/")
                name = parts[-2] if len(parts) >= 2 else Path(parts[-1]).stem
                query, year = query_from_name(name)
                cands = client.search_movie(query, year)
                self.ui_queue.put(("metadata_ready", res, cands, query, {}, None))
            else:
                query, year = query_from_name(res["source_folder"])
                cands = client.search_tv(query, year)
                layouts: dict = {}
                for c in cands[:3]:
                    lengths, note = derive_season_lengths(
                        client, c, int(res.get("max_episode") or 1))
                    layouts[(c.provider, c.id)] = (lengths, note)
                self.ui_queue.put(("metadata_ready", res, cands, query, layouts, None))
        except MetadataKeyMissing as exc:
            self.ui_queue.put(("metadata_ready", res, [], "", {}, ("key_missing", str(exc))))
        except MetadataError as exc:
            self.ui_queue.put(("metadata_ready", res, [], "", {}, ("error", str(exc))))
        except Exception as exc:  # noqa: BLE001
            self.ui_queue.put(("metadata_ready", res, [], "", {}, ("error", str(exc))))
        finally:
            if client is not None:
                client.close()

    def _handle_metadata_ready(self, msg) -> None:
        _, res, cands, query, layouts, err = msg
        self._metadata_inflight.discard(res["iid"])
        is_bulk = bool(getattr(self, "_bulk_lookup_active", False)
                       and getattr(self, "_bulk_lookup_current", None) is res)
        if err:
            etype, emsg = err
            self._append_log(f"Metadata lookup failed: {emsg}")
            retry = False
            if etype == "key_missing":
                saved = self._open_api_dialog(first_run=False)
                if saved:
                    self._start_metadata_lookup(res)
                    retry = True
                else:
                    messagebox.showinfo(
                        "Metadata API key needed",
                        "This lookup needs a TMDB API key. Click 'API keys & help' "
                        "in the top-right corner to add one.")
            else:
                messagebox.showerror("Metadata lookup failed", emsg)
            if is_bulk and not retry:
                self._complete_bulk_lookup(
                    added=False, stop_remaining=(etype == "key_missing"))
            return
        if not cands:
            messagebox.showinfo(
                "No matches",
                f"No metadata matches were found for '{query}'. Check the folder name "
                "or add the title/year manually in config.toml.")
            if is_bulk:
                self._complete_bulk_lookup(added=False, stop_remaining=False)
            return
        step_text = None
        cancel_label = "Cancel"
        if is_bulk:
            step = int(getattr(self, "_bulk_lookup_completed", 0) or 0) + 1
            total = int(getattr(self, "_bulk_lookup_total", 0) or step)
            step_text = f"New movie lookup {step} of {total}"
            cancel_label = "Stop asking"
        chosen = self._choose_metadata_candidate(
            res["kind"], query, cands, step_text=step_text, cancel_label=cancel_label)
        if chosen is None:
            if is_bulk:
                self._complete_bulk_lookup(added=False, stop_remaining=True)
            return
        state = getattr(self, "_bulk_flow_state", None)
        if is_bulk and state:
            mode = str(state.get("mode") or "run")
        else:
            mode = "dry-run" if self.mode_var.get().startswith("Preview") else "run"
        if res["kind"] == "movie":
            item = {
                "id": uuid.uuid4().hex, "kind": "movie", "movie_id": res["movie_id"],
                "mode": mode, "status": "waiting", "processed": 0, "total": None,
                "action": "", "source": res["source"], "show": chosen.display_name,
                "metadata_title": chosen.title, "metadata_year": chosen.year,
                "metadata_provider": chosen.provider,
            }
            item_source = res["source"]
            self.items.append(item)
            self._save_queue()
            self._refresh_tree()
            self._append_log(
                f"Added new movie to queue: '{chosen.display_name}' "
                f"(via {chosen.provider}) [{item_source}] - "
                f"{'dry-run' if mode == 'dry-run' else 'run'}")
            if is_bulk:
                self._complete_bulk_lookup(added=True)
        else:
            lengths, note = layouts.get((chosen.provider, chosen.id),
                                        ([int(res.get("max_episode") or 1)], ""))
            show_name = sanitize_title_for_path(chosen.title)
            if chosen.year:
                show_name += f" ({chosen.year})"
            series_def = {
                "source_folder": res["source_folder"],
                "show": show_name,
                "strategy": res["strategy"],
                "min_episode_minutes": 15.0,
                "max_episode_minutes": 60.0,
                "skip_disc_labels": ["bonus"],
                "backup_existing": False,
                "prefer_surround_audio": False,
                "season_lengths": [int(x) for x in lengths],
            }
            item = {
                "id": uuid.uuid4().hex, "kind": "series", "series_def": series_def,
                "mode": mode, "status": "waiting", "processed": 0, "total": None,
                "action": "", "source": res["source"], "show": show_name,
                "metadata_provider": chosen.provider,
            }
            self.items.append(item)
            self._save_queue()
            self._refresh_tree()
            self._append_log(
                f"Added new TV show to queue: '{show_name}' "
                f"({res['strategy']}, seasons {series_def['season_lengths']}, "
                f"via {chosen.provider}) [{res['source']}] - "
                f"{'dry-run' if mode == 'dry-run' else 'run'}")
            if note:
                self._append_log(f"  note: {note}")

    def _choose_metadata_candidate(self, kind: str, query: str, cands: list,
                                   step_text: str | None = None,
                                   cancel_label: str = "Cancel"):
        dlg = tk.Toplevel(self.root)
        dlg.title(f"{APP_NAME} — Choose metadata match")
        dlg.configure(bg=BG)
        dlg.geometry("860x600")
        dlg.minsize(720, 520)
        try:
            dlg.transient(self.root)
            if ICON_ICO.exists():
                dlg.iconbitmap(str(ICON_ICO))
        except Exception:  # noqa: BLE001
            pass
        dlg.grab_set()
        result: dict = {"candidate": None}
        outer = ttk.Frame(dlg, style="TFrame", padding=16)
        outer.pack(fill="both", expand=True)
        if step_text:
            tk.Label(outer, text=step_text, bg=BG, fg=CYAN,
                     font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x", pady=(0, 2))
        label_kind = "movie" if kind == "movie" else "TV show"
        tk.Label(outer, text=f"Choose the correct {label_kind} for “{query}”",
                 bg=BG, fg="#FFFFFF", font=("Segoe UI", 14, "bold"),
                 anchor="w").pack(fill="x")
        tk.Label(outer, text="If none of these is correct, cancel and rename the source folder "
                             "to a clearer title, then refresh the library.",
                 bg=BG, fg=MUTED, font=("Segoe UI", 9), anchor="w",
                 wraplength=810, justify="left").pack(fill="x", pady=(4, 8))
        cols = ("title", "year", "original", "provider", "match")
        tree = ttk.Treeview(outer, columns=cols, show="headings", height=9,
                            selectmode="browse")
        heads = {"title": "Title", "year": "Year", "original": "Original title",
                 "provider": "Source", "match": "Match"}
        widths = {"title": 260, "year": 65, "original": 260, "provider": 90, "match": 75}
        for c in cols:
            tree.heading(c, text=heads[c])
            tree.column(c, width=widths[c], anchor="w", sticky="w")
        tree.pack(fill="both", expand=True)
        overview = tk.Text(outer, height=6, wrap="word", bg=BG_PANEL, fg=FG,
                           font=("Segoe UI", 9), relief="flat", padx=10, pady=8,
                           state="disabled", selectbackground="#164E63")
        overview.pack(fill="x", pady=(8, 0))
        by_iid: dict[str, object] = {}
        for idx, cand in enumerate(cands):
            iid = str(idx)
            by_iid[iid] = cand
            provider = "TMDB" if cand.provider == "tmdb" else "TVmaze"
            tree.insert("", "end", iid=iid,
                        values=(cand.title, cand.year or "", cand.original_title or "",
                                provider, f"{cand.score * 100:.0f}%"))

        def show_overview(_event=None) -> None:
            sel = tree.selection()
            overview.configure(state="normal")
            overview.delete("1.0", "end")
            if sel:
                cand = by_iid.get(sel[0])
                if cand is not None:
                    overview.insert("end", cand.overview or "(no overview available)")
            overview.configure(state="disabled")

        def choose(_event=None) -> None:
            sel = tree.selection()
            if not sel:
                return
            result["candidate"] = by_iid.get(sel[0])
            dlg.destroy()

        tree.bind("<<TreeviewSelect>>", show_overview)
        tree.bind("<Double-1>", choose)
        if cands:
            tree.selection_set("0")
            show_overview()
        btns = ttk.Frame(outer, style="TFrame")
        btns.pack(fill="x", pady=(10, 0))
        ttk.Button(btns, text=cancel_label, command=dlg.destroy).pack(side="right")
        ttk.Button(btns, text="Use selected match", style="Accent.TButton",
                   command=choose).pack(side="right", padx=(0, 8))
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        self.root.wait_window(dlg)
        return result["candidate"]

    # ---------------------------------------------------------------- queue
    def _autofill_queue(self) -> None:
        if self.cfg is None or not self.auto_fill_var.get():
            return
        existing = {it.get("key") for it in self.items if it.get("kind") == "series"}
        added = 0
        for key, scfg in self.cfg.series.items():
            if key in existing:
                continue
            self.items.append({
                "id": uuid.uuid4().hex, "kind": "series", "key": key,
                "mode": "run", "status": "waiting", "processed": 0, "total": None,
                "action": "", "source": key, "show": scfg.show,
            })
            added += 1
        if added:
            self._save_queue()
            self._append_log(f"Auto-filled queue with {added} configured show(s).")

    @staticmethod
    def _format_eta(seconds) -> str:
        if seconds is None:
            return ""
        try:
            sec = max(0, int(round(float(seconds))))
        except (TypeError, ValueError):
            return ""
        if sec >= 3600:
            return f"{sec // 3600}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"
        return f"{sec // 60:02d}:{sec % 60:02d}"

    @staticmethod
    def _progress_bar_text(done: int, total: int | None) -> str:
        if not total:
            return ""
        frac = max(0.0, min(1.0, done / float(total)))
        filled = int(round(frac * 8))
        return "█" * filled + "░" * (8 - filled) + f" {int(round(frac * 100))}%"

    def _update_queue_totals(self) -> None:
        if not hasattr(self, "total_progress"):
            return
        items = list(self.items)
        if not items:
            self.total_progress["value"] = 0
            self.total_progress_var.set("0 / 0 tasks")
            return
        fractions: list[float] = []
        done_count = 0
        for it in items:
            total = it.get("total") or 0
            processed = int(it.get("processed") or 0)
            status = it.get("status")
            if total:
                fractions.append(max(0.0, min(1.0, processed / float(total))))
            elif status == "done":
                fractions.append(1.0)
            else:
                fractions.append(0.0)
            if status in ("done", "error", "stopped"):
                done_count += 1
        avg = sum(fractions) / len(fractions)
        self.total_progress["value"] = avg * 100.0
        current = next((it for it in items if it.get("id") == self.current_id), None)
        eta_part = ""
        if current is not None and current.get("eta_seconds") is not None:
            eta_part = f" · current ETA {self._format_eta(current.get('eta_seconds'))}"
        self.total_progress_var.set(
            f"{done_count}/{len(items)} tasks · {avg * 100:.0f}%{eta_part}")

    def _load_queue(self) -> list[dict]:
        if not QUEUE_FILE.exists():
            return []
        try:
            data = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
            items = []
            for it in data:
                if not isinstance(it, dict):
                    continue
                if "kind" not in it:
                    it["kind"] = "movie" if ("movie_id" in it and "key" not in it) else "series"
                if it.get("kind") == "series" and "key" not in it:
                    continue
                if it.get("kind") == "movie" and "movie_id" not in it:
                    continue
                if "source" not in it and "bron" in it:
                    it["source"] = it.pop("bron")
                status = it.get("status")
                if status in STATUS_MIGRATION:
                    status = STATUS_MIGRATION[status]
                if status == "running":
                    status = "waiting"
                it["status"] = status or "waiting"
                it.setdefault("id", uuid.uuid4().hex)
                it.setdefault("mode", "run")
                it.setdefault("processed", 0)
                it.setdefault("total", None)
                it.setdefault("eta_seconds", None)
                it.setdefault("speed", None)
                it.setdefault("action", "")
                it.setdefault("source", it.get("key", ""))
                it.setdefault("show", "")
                items.append(it)
            return items
        except Exception:  # noqa: BLE001
            return []

    def _save_queue(self) -> None:
        try:
            QUEUE_FILE.write_text(json.dumps(self.items, indent=2, ensure_ascii=False),
                                  encoding="utf-8")
        except OSError:
            pass

    def _selected_item(self) -> dict | None:
        sel = self.tree.selection()
        if not sel:
            return None
        for it in self.items:
            if it["id"] == sel[0]:
                return it
        return None

    def _item_is_running(self, it: dict | None) -> bool:
        return bool(it is not None and
                    (it.get("status") == "running" or it.get("id") == self.current_id))

    def _set_queue_hint(self, text: str) -> None:
        if hasattr(self, "queue_hint"):
            self.queue_hint.set(text)

    def _remove_selected(self) -> None:
        it = self._selected_item()
        if not it or self._item_is_running(it):
            return
        self.items = [x for x in self.items if x["id"] != it["id"]]
        self._save_queue()
        self._refresh_tree()
        self._append_log(f"Removed from queue: {it.get('show', it.get('source', ''))}")

    def _toggle_selected_mode(self) -> None:
        it = self._selected_item()
        if not it or self._item_is_running(it):
            return
        new_mode = "run" if it.get("mode") == "dry-run" else "dry-run"
        it["mode"] = new_mode
        it["processed"] = 0
        it["total"] = None
        it["eta_seconds"] = None
        it["speed"] = None
        it["action"] = f"Mode changed to {'dry-run' if new_mode == 'dry-run' else 'run'}"
        self._save_queue()
        self._refresh_tree(select_id=it["id"])
        self._append_log(f"Queue item '{it.get('show', '')}' mode changed to {new_mode}.")

    def _retry_failed(self) -> None:
        if self.cfg is None:
            messagebox.showerror("Retry failed", self.cfg_error or "No configuration")
            return
        try:
            state = StateStore(self.cfg.paths.state_db)
            try:
                failures = state.list_failures(500)
            finally:
                state.close()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Retry failed", str(exc))
            return
        show_map = {scfg.show.lower(): key for key, scfg in self.cfg.series.items()}
        failed_keys: set[str] = set()
        for failure in failures:
            try:
                rel = Path(str(failure.get("target") or "")).relative_to(
                    self.cfg.paths.series_dest)
                if rel.parts:
                    key = show_map.get(rel.parts[0].lower())
                    if key:
                        failed_keys.add(key)
                        continue
            except Exception:  # noqa: BLE001
                pass
            try:
                rel = Path(str(failure.get("source") or "")).relative_to(
                    self.cfg.paths.source_root)
                if rel.parts:
                    for key in self.cfg.series:
                        if key.lower() == rel.parts[0].lower():
                            failed_keys.add(key)
            except Exception:  # noqa: BLE001
                pass
        retried = 0
        for it in self.items:
            if it.get("status") == "error":
                it["status"] = "waiting"
                it["processed"] = 0
                it["total"] = None
                it["eta_seconds"] = None
                it["speed"] = None
                it["action"] = "Retrying failed task"
                retried += 1
        represented = {it.get("key") for it in self.items
                       if it.get("kind") == "series"
                       and it.get("status") in ("waiting", "running", "done", "stopped")}
        added = 0
        for key in sorted(failed_keys):
            if key in represented:
                continue
            scfg = self.cfg.series.get(key)
            if scfg is None:
                continue
            self.items.append({
                "id": uuid.uuid4().hex, "kind": "series", "key": key,
                "mode": "run", "status": "waiting", "processed": 0, "total": None,
                "eta_seconds": None, "speed": None, "action": "Retry failed task",
                "source": key, "show": scfg.show,
            })
            added += 1
        if not retried and not added:
            messagebox.showinfo(
                "Retry failed",
                f"No retryable failed tasks found ({len(failures)} failure record(s) "
                f"in state.db).")
            return
        self._save_queue()
        self._refresh_tree()
        self._append_log(f"Retry failed: reset {retried} failed queue item(s), "
                         f"added {added} show(s) from failures table "
                         f"({len(failures)} record(s)). Press Start queue to retry.")

    def _open_selected_log(self) -> None:
        it = self._selected_item()
        if not it:
            return
        log_path = it.get("last_log")
        target = Path(str(log_path)) if log_path else None
        if target is None or not target.exists():
            if self.cfg is not None:
                folder = self.cfg.paths.log_dir / str(it.get("show") or "")
                if folder.exists():
                    target = folder
        if target is None or not target.exists():
            messagebox.showinfo("Open log",
                                "No encode log is recorded for this task yet.")
            return
        try:
            os.startfile(str(target))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Open log", str(exc))

    def _move(self, delta: int) -> None:
        it = self._selected_item()
        if not it:
            self._set_queue_hint("Select a task in the queue first.")
            return
        if self._item_is_running(it):
            self._set_queue_hint("The running task cannot be moved. Select another row to reorder.")
            return
        i = self.items.index(it)
        j = i + delta
        if j < 0 or j >= len(self.items):
            return
        if not self._move_item_to(it["id"], j):
            return
        self._save_queue()
        self._refresh_tree(select_id=it["id"])
        name = it.get("show") or it.get("source") or "task"
        self._append_log(f"Moved '{name}' {'up' if delta < 0 else 'down'} to position {j + 1}.")

    def _clear_done(self) -> None:
        if self.running:
            return
        self.items = [x for x in self.items
                      if x.get("status") in ("waiting", "error", "stopped", "running")]
        self._save_queue()
        self._refresh_tree()

    def _move_item_to(self, item_id: str, target_index: int) -> bool:
        if not self.items:
            return False
        current_index = next((i for i, item in enumerate(self.items)
                              if item.get("id") == item_id), None)
        if current_index is None:
            return False
        target_index = max(0, min(len(self.items) - 1, target_index))
        if target_index == current_index:
            return False
        # Replace the list atomically so the queue worker never sees a half-updated order.
        reordered = list(self.items)
        item = reordered.pop(current_index)
        reordered.insert(target_index, item)
        self.items = reordered
        return True

    def _queue_drag_target_index(self, y: int) -> int | None:
        children = self.tree.get_children()
        if not children:
            return None
        target_iid = self.tree.identify_row(y)
        if target_iid:
            for idx, item in enumerate(self.items):
                if item.get("id") == target_iid:
                    return idx
        first_box = self.tree.bbox(children[0])
        last_box = self.tree.bbox(children[-1])
        if first_box and y < first_box[1]:
            return 0
        if last_box and y > last_box[1] + last_box[3]:
            return len(self.items) - 1
        return None

    def _on_queue_drag_start(self, event):
        self._drag_id = None
        self._drag_moved = False
        region = self.tree.identify_region(event.x, event.y)
        if region not in ("cell", "tree"):
            return None
        iid = self.tree.identify_row(event.y)
        if not iid or not self.tree.exists(iid):
            return None
        item = next((x for x in self.items if x.get("id") == iid), None)
        if item is None:
            return None
        self.tree.selection_set(iid)
        self.tree.focus(iid)
        if self._item_is_running(item):
            self._update_buttons()
            self._set_queue_hint("The running task cannot be moved. Select another row to reorder.")
            return "break"
        self._drag_id = iid
        self._drag_start_y = event.y
        self.tree.configure(cursor="fleur")
        self._update_buttons()
        return "break"

    def _on_queue_drag_motion(self, event):
        if not self._drag_id:
            return None
        if not self.tree.exists(self._drag_id):
            self._drag_id = None
            self.tree.configure(cursor="")
            return None
        if abs(event.y - self._drag_start_y) < 3 and not self._drag_moved:
            return "break"
        target_index = self._queue_drag_target_index(event.y)
        if target_index is None:
            return "break"
        current_index = next((i for i, item in enumerate(self.items)
                              if item.get("id") == self._drag_id), None)
        if current_index is None or target_index == current_index:
            return "break"
        if self._move_item_to(self._drag_id, target_index):
            self._drag_moved = True
            self.tree.move(self._drag_id, "", target_index)
            self.tree.selection_set(self._drag_id)
            self.tree.see(self._drag_id)
            self._set_queue_hint(
                f"Moving task to position {target_index + 1} - release to drop.")
        return "break"

    def _on_queue_drag_end(self, event):
        drag_id = self._drag_id
        self._drag_id = None
        try:
            self.tree.configure(cursor="")
        except Exception:  # noqa: BLE001
            pass
        if not drag_id:
            return None
        moved = self._drag_moved
        self._drag_moved = False
        if moved:
            self._save_queue()
            self._refresh_tree(select_id=drag_id)
            item = next((x for x in self.items if x.get("id") == drag_id), None)
            if item is not None:
                pos = self.items.index(item) + 1
                name = item.get("show") or item.get("source") or "task"
                self._append_log(f"Reordered queue: moved '{name}' to position {pos}.")
        else:
            self._update_buttons()
            self._update_queue_hint()
        return "break"

    def _update_queue_hint(self) -> None:
        if not hasattr(self, "queue_hint") or getattr(self, "_drag_id", None):
            return
        sel = self._selected_item()
        if sel is None:
            if self.running:
                self.queue_hint.set(
                    "Queue is running: drag a waiting row to choose which task runs next.")
            else:
                self.queue_hint.set(
                    "Drag a row to reorder the queue, or click a row and use the buttons below.")
            return
        status = sel.get("status", "waiting")
        name = sel.get("show") or sel.get("source") or "task"
        if self._item_is_running(sel):
            self.queue_hint.set(
                f"Running: {name}. The current task cannot be moved; drag another row to reorder.")
        else:
            self.queue_hint.set(
                f"Selected: {name} ({status}). Drag the row to reorder, or use the buttons below.")

    def _refresh_tree(self, select_id: str | None = None) -> None:
        selected = select_id or (self.tree.selection()[0] if self.tree.selection() else None)
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for position, it in enumerate(self.items, 1):
            total = it.get("total")
            done = int(it.get("processed") or 0)
            prog = self._progress_bar_text(done, total)
            if not prog and done:
                prog = str(done)
            eta = self._format_eta(it.get("eta_seconds"))
            speed = it.get("speed")
            speed_text = f"{float(speed) * 60:.1f} ep/min" if speed else ""
            mode = "dry-run" if it.get("mode") == "dry-run" else "run"
            status = it.get("status", "waiting")
            tags = (status,) if status in ("done", "error", "running", "stopped") else ()
            self.tree.insert("", "end", iid=it["id"], tags=tags,
                             values=(position, it.get("source", ""), it.get("show", ""),
                                     mode, status, prog, eta, speed_text,
                                     it.get("action", "")))
        if selected and self.tree.exists(selected):
            self.tree.selection_set(selected)
        self._update_buttons()
        self._update_queue_totals()

    def _update_buttons(self) -> None:
        self.start_btn.configure(
            state="disabled" if (self.running or self.lock_error) else "normal")
        self.stop_btn.configure(state="normal" if self.running else "disabled")
        self.pause_btn.configure(state="normal" if self.running else "disabled")
        if not self.running:
            self.pause_btn.configure(text="⏸ Pause")
        selected = self._selected_item()
        has_selection = selected is not None
        can_edit_selected = has_selection and not self._item_is_running(selected)
        for b in (self.remove_btn, self.up_btn, self.down_btn, self.mode_btn):
            b.configure(state="normal" if can_edit_selected else "disabled")
        self.log_btn.configure(state="normal" if has_selection else "disabled")
        has_done = any(it.get("status") == "done" for it in self.items)
        self.clear_btn.configure(
            state="normal" if (not self.running and has_done) else "disabled")
        self.retry_btn.configure(state="normal" if not self.running else "disabled")
        self._update_queue_hint()

    # -------------------------------------------------------------- logging
    def _append_log(self, line: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"{ts} {line}\n")
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > 4000:
            self.log_text.delete("1.0", f"{line_count - 3500}.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _open_logs(self) -> None:
        try:
            target = self.cfg.paths.log_dir if self.cfg else PROJECT_DIR / "logs"
            target.mkdir(parents=True, exist_ok=True)
            os.startfile(str(target))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Log folder", str(exc))

    # --------------------------------------------------------------- worker
    def _thread_log(self, msg: str) -> None:
        self.ui_queue.put(("log", msg))

    def _thread_progress(self, ev: dict) -> None:
        self.ui_queue.put(("progress", self.current_id, ev))

    def _resume_stopped_items(self) -> int:
        """Put stopped (interrupted) items back in the queue as waiting, in queue order."""
        resumed = 0
        for it in self.items:
            if it.get("status") == "stopped":
                it["status"] = "waiting"
                it["action"] = "Resuming stopped task"
                resumed += 1
        return resumed

    def _start_queue(self) -> None:
        if self.running:
            return
        if self.cfg is None:
            messagebox.showerror("Configuration", self.cfg_error or "No configuration")
            return
        if self.lock_error:
            messagebox.showerror("Already running", self.lock_error)
            return
        if not any(it.get("status") in ("waiting", "stopped") for it in self.items):
            messagebox.showinfo("Queue", "There are no waiting tasks in the queue.")
            return
        resumed = self._resume_stopped_items()
        if resumed:
            self._append_log(f"Resuming {resumed} stopped task(s) before continuing the queue.")
        self._save_settings()
        self._save_queue()
        self.running = True
        self.stop_event.clear()
        self.pause_event.clear()
        self.pause_btn.configure(text="⏸ Pause")
        self._update_buttons()
        pending_ids = [it["id"] for it in self.items if it.get("status") == "waiting"]
        if resumed:
            self._refresh_tree()
        keep_awake = bool(self.keep_awake_var.get())
        after_action = self.after_action_var.get()
        only_success = bool(self.only_success_var.get())
        self.worker = threading.Thread(
            target=self._process_queue,
            args=(pending_ids, keep_awake, after_action, only_success),
            daemon=True)
        self.worker.start()

    def _stop_queue(self) -> None:
        if not self.running:
            return
        self.stop_event.set()
        self._append_log("Stop requested: the queue will stop after the current task/episode.")
        self.stop_btn.configure(state="disabled")

    def _toggle_pause(self) -> None:
        if not self.running:
            return
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.pause_btn.configure(text="⏸ Pause")
            self._append_log("Resumed.")
            self.current_var.set("Queue running")
        else:
            self.pause_event.set()
            self.pause_btn.configure(text="▶ Resume")
            self._append_log("Paused: waiting for the current step/episode to finish.")
            self.current_var.set("Queue paused")

    def _process_queue(self, pending_ids: list[str], keep_awake: bool,
                       after_action: str, only_success: bool) -> None:
        state = None
        had_error = False
        any_real_run = False
        guard = AwakeGuard(keep_awake)
        if guard.start():
            self._thread_log("Sleep prevention enabled: the computer will stay awake while the queue runs.")
        try:
            state = StateStore(self.cfg.paths.state_db)
            pending = set(pending_ids)
            while pending:
                while self.pause_event.is_set() and not self.stop_event.is_set():
                    time.sleep(0.3)
                if self.stop_event.is_set():
                    break
                # Pick the next waiting task in the current queue order, so drag/button
                # reordering also works while the queue is running.
                item = next((x for x in self.items
                             if x.get("id") in pending and x.get("status") == "waiting"), None)
                if item is None:
                    break
                item_id = item["id"]
                pending.discard(item_id)
                self.current_id = item_id
                self.ui_queue.put(("status", item_id, "running", "", None, 0))
                kind = item.get("kind", "series")
                dry = item.get("mode") == "dry-run"
                if not dry:
                    any_real_run = True
                self.ui_queue.put(("log", f"=== Starting task: {item.get('source', '')} -> "
                                          f"{item.get('show', '')} "
                                          f"({'dry-run' if dry else 'run'}) ==="))
                try:
                    if kind == "movie":
                        metadata = None
                        if item.get("metadata_title"):
                            metadata = {"title": item.get("metadata_title"),
                                        "year": item.get("metadata_year")}
                        ok = run_movie_entry(
                            self.cfg, item["movie_id"], dry_run=dry, hb=self.hb,
                            ffprobe=self.ffprobe, state=state,
                            log=self._thread_log, progress=self._thread_progress,
                            should_stop=self.stop_event.is_set,
                            should_pause=self.pause_event.is_set, keep_awake=False,
                            metadata=metadata)
                    else:
                        series_def = item.get("series_def")
                        scfg = None
                        ok = False
                        if series_def:
                            try:
                                scfg = SeriesConfig(**series_def)
                            except Exception as exc:  # noqa: BLE001
                                self._thread_log(f"ERROR: invalid stored series definition: {exc}")
                                scfg = None
                        else:
                            scfg = self.cfg.series.get(item.get("key", ""))
                            if scfg is None:
                                self._thread_log(f"ERROR: show '{item.get('key')}' no longer exists in config.toml")
                        if scfg is not None:
                            ok = run_job(
                                self.cfg, scfg, dry_run=dry, hb=self.hb,
                                ffprobe=self.ffprobe, state=state,
                                log=self._thread_log, progress=self._thread_progress,
                                should_stop=self.stop_event.is_set,
                                should_pause=self.pause_event.is_set, keep_awake=False)
                    status = "done" if ok else ("stopped" if self.stop_event.is_set() else "error")
                except Exception as exc:  # noqa: BLE001
                    self._thread_log(f"UNEXPECTED ERROR: {exc}")
                    status = "error"
                if status == "error":
                    had_error = True
                self.ui_queue.put(("status", item_id, status, "", None, None))
                self.ui_queue.put(("log", f"=== Task finished with status: {status} ==="))
                if self.stop_event.is_set():
                    break
        finally:
            if state is not None:
                state.close()
            if guard.active:
                guard.stop()
                self._thread_log("Sleep prevention released.")
            stopped = self.stop_event.is_set()
            if after_action != "Do nothing":
                allowed = (not stopped and any_real_run
                           and (not had_error or not only_success))
                if allowed:
                    perform_after_action(after_action, self._thread_log)
                else:
                    self._thread_log(f"After-run action '{after_action}' skipped "
                                     "(queue stopped, had errors, or only dry-run tasks).")
            self.ui_queue.put(("worker_done",))

    # -------------------------------------------------------------- UI poll
    def _poll_ui(self) -> None:
        try:
            while True:
                msg = self.ui_queue.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self._append_log(msg[1])
                elif kind == "index_ready":
                    self.results = msg[1]
                    self.index_loading = False
                    self._refresh_results()
                elif kind == "index_error":
                    self.index_loading = False
                    self.index_status.set("Error while scanning the library")
                    self._append_log(f"ERROR while scanning library: {msg[1]}")
                elif kind == "metadata_ready":
                    self._handle_metadata_ready(msg)
                elif kind == "preview_ready":
                    _, dlg, key, result, error = msg
                    self._handle_preview_ready(dlg, key, result, error)
                elif kind == "plex_renames_ready":
                    _, dlg, rows, error = msg
                    self._handle_plex_renames_ready(dlg, rows, error)
                elif kind == "series_discovery_ready":
                    _, dlg, found, error = msg
                    self._handle_series_discovery(dlg, found, error)
                elif kind == "series_proposal_ready":
                    _, dlg, folder, rid, proposal, error = msg
                    self._handle_series_proposal(dlg, folder, rid, proposal, error)
                elif kind == "startup_key_test":
                    _, key_ok, key_msg, key_src = msg
                    if key_ok:
                        self._append_log(f"TMDB key check OK ({key_src}).")
                    else:
                        self._append_log(f"TMDB key check FAILED ({key_src}): {key_msg}")
                        self.metadata_status.set("Metadata: TMDB key problem — see log")
                elif kind == "startup_preflight":
                    checks = msg[1]
                    ok = sum(1 for c in checks if getattr(c, "status", "") == "ok")
                    warn = sum(1 for c in checks if getattr(c, "status", "") == "warn")
                    err = sum(1 for c in checks if getattr(c, "status", "") == "error")
                    self._append_log(f"Startup config check: {ok} OK, "
                                     f"{warn} warning(s), {err} error(s).")
                    for chk in checks:
                        if getattr(chk, "status", "ok") != "ok":
                            self._append_log(
                                f"  [{getattr(chk, 'status', 'error').upper()}] "
                                f"{getattr(chk, 'name', '')}: {getattr(chk, 'detail', '')}")
                elif kind == "preflight_ready":
                    _, dlg, checks, error = msg
                    self._handle_preflight_ready(dlg, checks, error)
                elif kind == "api_test_ready":
                    _, dlg, key, ok, msg_text = msg
                    try:
                        exists = bool(dlg.winfo_exists())
                    except Exception:  # noqa: BLE001
                        exists = False
                    if not exists:
                        continue
                    status_var = dlg._bv_status_var
                    status_lbl = dlg._bv_status_lbl
                    save_btn = dlg._bv_save_btn
                    result = dlg._bv_result
                    if ok:
                        status_var.set("✓ " + msg_text + " Saved locally securely.")
                        status_lbl.configure(fg=GREEN)
                        save_tmdb_api_key(self.cfg.metadata.secrets_file, key)
                        self.cfg.metadata.tmdb_api_key = key
                        self._metadata_prompt_dismissed = True
                        self._save_settings()
                        self._update_metadata_status()
                        result["saved"] = True
                        self._append_log("TMDB key tested successfully and saved locally "
                                         f"({tmdb_key_source(self.cfg)}).")
                        dlg.after(900, dlg.destroy)
                    else:
                        status_var.set("✗ " + msg_text)
                        status_lbl.configure(fg=RED)
                        result["saved"] = False
                        try:
                            save_btn.configure(state="normal")
                        except Exception:  # noqa: BLE001
                            pass
                        self._append_log(f"TMDB key test failed: {msg_text}")
                elif kind == "status":
                    _, item_id, status, action, total, processed = msg
                    it = next((x for x in self.items if x["id"] == item_id), None)
                    if it is not None:
                        it["status"] = status
                        if action is not None:
                            it["action"] = action
                        if total is not None:
                            it["total"] = total
                        if processed is not None:
                            it["processed"] = processed
                        self._save_queue()
                        self._refresh_tree()
                        self.current_var.set(f"Task: {it.get('source')} -> {it.get('show')}  |  "
                                             f"status: {status}  |  {it.get('action', '')}")
                        if status in ("done", "error", "stopped"):
                            self.progress_var.set("")
                elif kind == "progress":
                    _, item_id, ev = msg
                    it = next((x for x in self.items if x["id"] == item_id), None)
                    if it is None:
                        continue
                    etype = ev.get("event")
                    if etype == "job_start":
                        it["total"] = ev.get("total_episodes")
                        it["processed"] = 0
                        it["started_at"] = datetime.now().timestamp()
                        it["eta_seconds"] = None
                        it["speed"] = None
                        it["last_log"] = None
                        it["last_error"] = None
                        self.progress["value"] = 0
                        self.progress_var.set(f"0 / {it['total']}")
                    elif etype == "disc_start":
                        it["action"] = f"Disc {ev.get('label')} ({ev.get('index')}/{ev.get('count')})"
                    elif etype == "episode":
                        if ev.get("log"):
                            it["last_log"] = str(ev.get("log"))
                        if ev.get("error"):
                            it["last_error"] = str(ev.get("error"))
                        it["processed"] = (int(it.get("processed") or 0)
                                           + int(ev.get("units", 1)))
                        action_text = (f"{str(ev.get('status', '')).upper()}: "
                                       f"{ev.get('target', '')}")
                        if ev.get("error"):
                            action_text += f" — {ev.get('error')}"
                        it["action"] = action_text
                        total = it.get("total") or 0
                        processed = int(it.get("processed") or 0)
                        started = it.get("started_at")
                        if total and processed > 0 and started:
                            elapsed = max(1.0, datetime.now().timestamp() - float(started))
                            it["speed"] = processed / elapsed
                            remaining = max(0, total - processed)
                            it["eta_seconds"] = elapsed * remaining / processed
                        if total:
                            self.progress["value"] = min(100.0, 100.0 * processed / total)
                            self.progress_var.set(f"{processed} / {total}")
                    elif etype == "disc_done":
                        it["action"] = f"Disc {ev.get('label')} done"
                    elif etype == "job_end":
                        it["action"] = (f"Done: {ev.get('success', 0)} ok, "
                                        f"{ev.get('skipped', 0)} skipped, "
                                        f"{ev.get('failures', 0)} error(s)")
                        it["eta_seconds"] = None
                        if it.get("mode") != "dry-run":
                            self.progress["value"] = 100.0
                            total = it.get("total") or 0
                            if total:
                                self.progress_var.set(f"{it['processed']} / {total}")
                        else:
                            self.progress["value"] = 100.0
                            self.progress_var.set("dry-run complete")
                    self._save_queue()
                    self._refresh_tree()
                elif kind == "worker_done":
                    self.running = False
                    self.current_id = None
                    self.pause_event.clear()
                    self.pause_btn.configure(text="⏸ Pause")
                    self._update_buttons()
                    self.current_var.set("Queue finished" if not self.stop_event.is_set()
                                         else "Queue stopped")
                    self._append_log("Queue finished." if not self.stop_event.is_set()
                                     else "Queue stopped on request.")
                    self._save_queue()
                    self._refresh_tree()
        except queue.Empty:
            pass
        self.root.after(100, self._poll_ui)

    def _release_lock(self) -> None:
        if self.instance_lock is not None:
            try:
                self.instance_lock.release()
            finally:
                self.instance_lock = None

    def _on_close(self) -> None:
        if self.running:
            messagebox.showinfo("Busy", "The queue is still running. Click 'Stop' first "
                                        "and wait until the current task has finished.")
            return
        self._save_settings()
        self._save_queue()
        self._release_lock()
        self.root.destroy()


def _set_windows_app_user_model_id() -> None:
    """Give BitVault its own taskbar identity/icon on every Windows monitor."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "Urtrex.BitVault.DesktopApp")
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    _set_windows_app_user_model_id()
    root = tk.Tk()
    app = BitVaultGUI(root)
    try:
        if "--self-test" in sys.argv:
            root.update()
            root.after(200, root.destroy)
            root.mainloop()
            return 0
        root.mainloop()
        return 0
    finally:
        app._release_lock()


if __name__ == "__main__":
    sys.exit(main())
