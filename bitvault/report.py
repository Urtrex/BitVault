"""Exportable JSON/HTML reports for dry-runs and completed runs."""

from __future__ import annotations

import html
import json
import re
from datetime import datetime
from pathlib import Path

from .config import Config


def _report_dir(cfg: Config) -> Path:
    return cfg.paths.log_dir / "reports"


def write_job_reports(cfg: Config, show: str, dry_run: bool,
                      events: list[dict], log=print) -> tuple[Path, Path]:
    out_dir = _report_dir(cfg)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[<>:"/\\|?*]', "_", show).strip() or "report"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    mode = "dryrun" if dry_run else "run"
    json_path = out_dir / f"{safe}_{stamp}_{mode}.json"
    html_path = out_dir / f"{safe}_{stamp}_{mode}.html"
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "show": show, "mode": mode, "events": events,
    }
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                         encoding="utf-8")
    rows = []
    for ev in events:
        rows.append("<tr>" + "".join(
            f"<td>{html.escape(str(ev.get(k, '')))}</td>"
            for k in ("event", "status", "label", "target", "units", "success",
                      "skipped", "failures")) + "</tr>")
    doc = (
        "<!doctype html><html><head><meta charset='utf-8'><title>"
        + html.escape(f"BitVault {mode} report - {show}") +
        "</title><style>body{font-family:Segoe UI,Arial,sans-serif;margin:24px;}"
        "table{border-collapse:collapse;width:100%;font-size:13px;}"
        "td,th{border:1px solid #cbd5e1;padding:4px 8px;text-align:left;}"
        "th{background:#e2e8f0;}</style></head><body>"
        f"<h1>BitVault {mode} report: {html.escape(show)}</h1>"
        f"<p>Generated: {html.escape(payload['generated_at'])}</p>"
        "<table><thead><tr><th>Event</th><th>Status</th><th>Disc/Label</th>"
        "<th>Target</th><th>Units</th><th>Success</th><th>Skipped</th>"
        "<th>Failures</th></tr></thead><tbody>" + "".join(rows) +
        "</tbody></table></body></html>")
    html_path.write_text(doc, encoding="utf-8")
    log(f"Report saved: {json_path} and {html_path}")
    return json_path, html_path
