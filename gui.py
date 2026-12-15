#!/usr/bin/env python3
"""Media Organizer app: search for a movie or TV show, add it to the queue and let HandBrake do the work.

Start it from PyCharm (right-click -> Run 'gui'), from the desktop shortcut,
or with:  pythonw gui.py
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import uuid
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import messagebox, ttk

from media_organizer.config import load_config
from media_organizer.movies import run_movie_entry, scan_movie_entries
from media_organizer.pipeline import run_job
from media_organizer.state import StateStore
from media_organizer.tools import check_tools, resolve_tool

PROJECT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT_DIR / "config.toml"
QUEUE_FILE = PROJECT_DIR / "queue.json"

MODE_RUN = "Run (convert and add to Plex)"
MODE_DRY = "Preview only (dry-run)"
STATUS_MIGRATION = {
    "wachtend": "waiting",
    "bezig": "running",
    "klaar": "done",
    "fout": "error",
    "gestopt": "stopped",
}


class MediaOrganizerGUI:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Media Organizer")
        self.root.geometry("1180x880")
        self.root.minsize(980, 700)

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

        self.items: list[dict] = self._load_queue()
        self.ui_queue: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.running = False
        self.current_id: str | None = None

        self.results: list[dict] = []
        self.result_by_iid: dict[str, dict] = {}
        self.index_loading = False

        self._build_ui()
        self._refresh_tree()
        self.root.after(100, self._poll_ui)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        if self.cfg_error:
            self._append_log(f"CONFIGURATION ERROR: {self.cfg_error}")
            self._append_log("Check config.toml and the tool paths.")
            self.index_status.set("Configuration error")
        else:
            self._append_log(f"Config loaded: {CONFIG_PATH}")
            self._start_index_scan()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass

        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill="both", expand=True)

        intro = ttk.Label(
            outer, anchor="w",
            text="Type a movie or TV show name, pick a result, add it to the queue, then click 'Start queue'.")
        intro.pack(fill="x", pady=(0, 6))

        # --- Search ---
        search_frame = ttk.LabelFrame(outer, text="1. Find a movie or TV show", padding=8)
        search_frame.pack(fill="x")

        row1 = ttk.Frame(search_frame)
        row1.pack(fill="x")
        ttk.Label(row1, text="Search:").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(row1, textvariable=self.search_var, width=44)
        self.search_entry.pack(side="left", padx=(6, 8))
        self.search_entry.bind("<KeyRelease>", lambda _e: self._refresh_results())
        self.search_entry.bind("<Return>", lambda _e: self._refresh_results())
        ttk.Button(row1, text="Search", command=self._refresh_results).pack(side="left")
        ttk.Button(row1, text="Refresh library", command=self._start_index_scan).pack(side="left", padx=(8, 0))
        self.index_status = tk.StringVar(value="Scanning library...")
        ttk.Label(row1, textvariable=self.index_status).pack(side="left", padx=(12, 0))

        row2 = ttk.Frame(search_frame)
        row2.pack(fill="both", expand=True, pady=(8, 0))
        cols = ("type", "source", "show", "target", "info")
        self.results_tree = ttk.Treeview(row2, columns=cols, show="headings", height=7,
                                         selectmode="browse")
        heads = {"type": "Type", "source": "Source", "show": "Title",
                 "target": "Plex destination", "info": "Info"}
        widths = {"type": 60, "source": 300, "show": 180, "target": 330, "info": 250}
        for c in cols:
            self.results_tree.heading(c, text=heads[c])
            self.results_tree.column(c, width=widths[c], anchor="w",
                                     stretch=(c in ("source", "target", "info")))
        self.results_tree.pack(side="left", fill="both", expand=True)
        rsb = ttk.Scrollbar(row2, orient="vertical", command=self.results_tree.yview)
        rsb.pack(side="right", fill="y")
        self.results_tree.configure(yscrollcommand=rsb.set)
        self.results_tree.bind("<Double-1>", lambda _e: self._add_selected_result())

        row3 = ttk.Frame(search_frame)
        row3.pack(fill="x", pady=(8, 0))
        ttk.Label(row3, text="Mode:").pack(side="left")
        self.mode_var = tk.StringVar(value=MODE_RUN)
        ttk.Combobox(row3, textvariable=self.mode_var, state="readonly", width=32,
                     values=[MODE_RUN, MODE_DRY]).pack(side="left", padx=(6, 12))
        ttk.Button(row3, text="Add to queue (or double-click)",
                   command=self._add_selected_result).pack(side="left")

        # --- Queue ---
        q_frame = ttk.LabelFrame(outer, text="2. Queue", padding=8)
        q_frame.pack(fill="both", expand=True, pady=(10, 8))
        qcols = ("source", "show", "mode", "status", "progress", "action")
        self.tree = ttk.Treeview(q_frame, columns=qcols, show="headings", height=8,
                                 selectmode="browse")
        qheads = {"source": "Source", "show": "Title", "mode": "Mode", "status": "Status",
                  "progress": "Progress", "action": "Current action"}
        qwidths = {"source": 210, "show": 190, "mode": 90, "status": 95,
                   "progress": 85, "action": 320}
        for c in qcols:
            self.tree.heading(c, text=qheads[c])
            self.tree.column(c, width=qwidths[c], anchor="w", stretch=(c == "action"))
        self.tree.pack(side="left", fill="both", expand=True)
        qsb = ttk.Scrollbar(q_frame, orient="vertical", command=self.tree.yview)
        qsb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=qsb.set)

        qbtns = ttk.Frame(outer)
        qbtns.pack(fill="x")
        self.remove_btn = ttk.Button(qbtns, text="Remove", command=self._remove_selected)
        self.remove_btn.pack(side="left")
        self.up_btn = ttk.Button(qbtns, text="Move up", command=lambda: self._move(-1))
        self.up_btn.pack(side="left", padx=(6, 0))
        self.down_btn = ttk.Button(qbtns, text="Move down", command=lambda: self._move(1))
        self.down_btn.pack(side="left", padx=(6, 0))
        self.clear_btn = ttk.Button(qbtns, text="Clear finished", command=self._clear_done)
        self.clear_btn.pack(side="left", padx=(6, 0))
        ttk.Button(qbtns, text="Open log folder", command=self._open_logs).pack(side="right")

        ctrl = ttk.Frame(outer)
        ctrl.pack(fill="x", pady=(10, 4))
        self.start_btn = ttk.Button(ctrl, text="Start queue", command=self._start_queue)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(ctrl, text="Stop (after current task)", command=self._stop_queue,
                                   state="disabled")
        self.stop_btn.pack(side="left", padx=(8, 0))
        self.progress = ttk.Progressbar(ctrl, mode="determinate", maximum=100)
        self.progress.pack(side="left", fill="x", expand=True, padx=(14, 8))
        self.progress_var = tk.StringVar(value="0 / 0")
        ttk.Label(ctrl, textvariable=self.progress_var, width=16).pack(side="left")

        self.current_var = tk.StringVar(value="No task running")
        ttk.Label(outer, textvariable=self.current_var, anchor="w").pack(fill="x")

        log_frame = ttk.LabelFrame(outer, text="Live log", padding=6)
        log_frame.pack(fill="both", expand=True, pady=(6, 0))
        self.log_text = tk.Text(log_frame, height=10, wrap="word", state="disabled",
                                font=("Consolas", 9))
        self.log_text.pack(side="left", fill="both", expand=True)
        lsb = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        lsb.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=lsb.set)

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
                label = f"Series\\{scfg.show}"
                results.append({
                    "iid": f"series:{key}", "kind": "series", "key": key,
                    "type": "TV show", "source": key, "show": scfg.show,
                    "target": label,
                    "info": f"configured ({scfg.strategy})",
                    "resolved": True,
                    "search": f"{key} {scfg.show} series tv show".lower(),
                    "sort": (0, scfg.show.lower()),
                })
            movie_entries = scan_movie_entries(self.cfg)
            movies_root = self.cfg.paths.movies_dest
            for e in movie_entries:
                if e.target is not None:
                    try:
                        target = str(e.target.target_path.relative_to(movies_root))
                    except ValueError:
                        target = str(e.target.target_path)
                    show = e.target.plex_folder.name
                    resolved = True
                else:
                    target = "-"
                    show = Path(e.display).stem
                    resolved = False
                results.append({
                    "iid": f"movie:{e.entry_id}", "kind": "movie",
                    "movie_id": e.entry_id, "type": "Movie", "source": e.display,
                    "show": show, "target": target, "info": e.info,
                    "resolved": resolved,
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
        filtered = [r for r in self.results
                    if all(tok in r["search"] for tok in tokens)]
        filtered.sort(key=lambda r: r["sort"])
        for r in filtered[:500]:
            self.result_by_iid[r["iid"]] = r
            info = r["info"]
            if r["kind"] == "movie" and not r["resolved"]:
                info = "⚠ " + info
            self.results_tree.insert("", "end", iid=r["iid"],
                                     values=(r["type"], r["source"], r["show"],
                                             r["target"], info))
        if self.results:
            movies = len([r for r in self.results if r["kind"] == "movie"])
            shows = len([r for r in self.results if r["kind"] == "series"])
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
        if res["kind"] == "movie" and not res.get("resolved"):
            messagebox.showinfo(
                "Cannot add automatically",
                f"This movie has no unique Plex destination:\n{res['info']}\n\n"
                "The movie was not added to the queue.")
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

    # ---------------------------------------------------------------- queue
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
                # migrate old Dutch status/field names from earlier versions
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

    def _remove_selected(self) -> None:
        if self.running:
            return
        it = self._selected_item()
        if not it or it.get("status") == "running":
            return
        self.items = [x for x in self.items if x["id"] != it["id"]]
        self._save_queue()
        self._refresh_tree()

    def _move(self, delta: int) -> None:
        if self.running:
            return
        it = self._selected_item()
        if not it:
            return
        i = self.items.index(it)
        j = i + delta
        if j < 0 or j >= len(self.items):
            return
        self.items[i], self.items[j] = self.items[j], self.items[i]
        self._save_queue()
        self._refresh_tree(select_id=it["id"])

    def _clear_done(self) -> None:
        if self.running:
            return
        self.items = [x for x in self.items
                      if x.get("status") in ("waiting", "error", "stopped", "running")]
        self._save_queue()
        self._refresh_tree()

    def _refresh_tree(self, select_id: str | None = None) -> None:
        selected = select_id or (self.tree.selection()[0] if self.tree.selection() else None)
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for it in self.items:
            total = it.get("total")
            done = it.get("processed", 0)
            prog = f"{done}/{total}" if total else (str(done) if done else "")
            mode = "dry-run" if it.get("mode") == "dry-run" else "run"
            self.tree.insert("", "end", iid=it["id"],
                             values=(it.get("source", ""), it.get("show", ""), mode,
                                     it.get("status", "waiting"), prog,
                                     it.get("action", "")))
        if selected and self.tree.exists(selected):
            self.tree.selection_set(selected)
        self._update_buttons()

    def _update_buttons(self) -> None:
        self.start_btn.configure(state="disabled" if self.running else "normal")
        self.stop_btn.configure(state="normal" if self.running else "disabled")
        state = "disabled" if self.running else "normal"
        for b in (self.remove_btn, self.up_btn, self.down_btn, self.clear_btn):
            b.configure(state=state)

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

    def _start_queue(self) -> None:
        if self.running:
            return
        if self.cfg is None:
            messagebox.showerror("Configuration", self.cfg_error or "No configuration")
            return
        if not any(it.get("status") == "waiting" for it in self.items):
            messagebox.showinfo("Queue", "There are no waiting tasks in the queue.")
            return
        self.running = True
        self.stop_event.clear()
        self._update_buttons()
        pending_ids = [it["id"] for it in self.items if it.get("status") == "waiting"]
        self.worker = threading.Thread(target=self._process_queue, args=(pending_ids,),
                                       daemon=True)
        self.worker.start()

    def _stop_queue(self) -> None:
        if not self.running:
            return
        self.stop_event.set()
        self._append_log("Stop requested: the queue will stop after the current task/episode.")
        self.stop_btn.configure(state="disabled")

    def _process_queue(self, pending_ids: list[str]) -> None:
        state = None
        try:
            state = StateStore(self.cfg.paths.state_db)
            for item_id in pending_ids:
                if self.stop_event.is_set():
                    break
                item = next((x for x in self.items if x["id"] == item_id), None)
                if item is None or item.get("status") != "waiting":
                    continue
                self.current_id = item_id
                self.ui_queue.put(("status", item_id, "running", "", None, 0))
                kind = item.get("kind", "series")
                dry = item.get("mode") == "dry-run"
                self.ui_queue.put(("log", f"=== Starting task: {item.get('source', '')} -> "
                                          f"{item.get('show', '')} "
                                          f"({'dry-run' if dry else 'run'}) ==="))
                try:
                    if kind == "movie":
                        ok = run_movie_entry(
                            self.cfg, item["movie_id"], dry_run=dry, hb=self.hb,
                            ffprobe=self.ffprobe, state=state,
                            log=self._thread_log, progress=self._thread_progress,
                            should_stop=self.stop_event.is_set)
                    else:
                        scfg = self.cfg.series.get(item.get("key", ""))
                        if scfg is None:
                            self._thread_log(f"ERROR: show '{item.get('key')}' no longer exists in config.toml")
                            ok = False
                        else:
                            ok = run_job(
                                self.cfg, scfg, dry_run=dry, hb=self.hb,
                                ffprobe=self.ffprobe, state=state,
                                log=self._thread_log, progress=self._thread_progress,
                                should_stop=self.stop_event.is_set)
                    status = "done" if ok else ("stopped" if self.stop_event.is_set() else "error")
                except Exception as exc:  # noqa: BLE001
                    self._thread_log(f"UNEXPECTED ERROR: {exc}")
                    status = "error"
                self.ui_queue.put(("status", item_id, status, "", None, None))
                self.ui_queue.put(("log", f"=== Task finished with status: {status} ==="))
                if self.stop_event.is_set():
                    break
        finally:
            if state is not None:
                state.close()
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
                        self.progress["value"] = 0
                        self.progress_var.set(f"0 / {it['total']}")
                    elif etype == "disc_start":
                        it["action"] = f"Disc {ev.get('label')} ({ev.get('index')}/{ev.get('count')})"
                    elif etype == "episode":
                        it["processed"] = int(it.get("processed") or 0) + 1
                        it["action"] = f"{str(ev.get('status', '')).upper()}: {ev.get('target', '')}"
                        total = it.get("total") or 0
                        if total:
                            self.progress["value"] = min(100.0, 100.0 * it["processed"] / total)
                            self.progress_var.set(f"{it['processed']} / {total}")
                    elif etype == "disc_done":
                        it["action"] = f"Disc {ev.get('label')} done"
                    elif etype == "job_end":
                        it["action"] = (f"Done: {ev.get('success', 0)} ok, "
                                        f"{ev.get('skipped', 0)} skipped, "
                                        f"{ev.get('failures', 0)} error(s)")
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

    def _on_close(self) -> None:
        if self.running:
            messagebox.showinfo("Busy", "The queue is still running. Click 'Stop' first "
                                        "and wait until the current task has finished.")
            return
        self._save_queue()
        self.root.destroy()


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    root = tk.Tk()
    app = MediaOrganizerGUI(root)
    if "--self-test" in sys.argv:
        root.update()
        root.after(200, root.destroy)
        root.mainloop()
        return 0
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
