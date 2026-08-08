"""Status summaries and xlsx / csv exports for a job."""
from __future__ import annotations

import csv
import json
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from .store import JobStore, RECIPIENT_STATUSES

COLUMNS = ("id", "row_no", "email", "status", "message_id", "error", "attempts",
           "sending_at", "sent_at", "updated_at")
ENGAGEMENT_COLUMNS = ("opens", "clicks", "first_open", "first_click")


def _engagement_row(eng: dict, r) -> list:
    e = eng.get(r["message_id"]) or {}
    return [e.get("opens") or 0, e.get("clicks") or 0, e.get("first_open") or "", e.get("first_click") or ""]


def summary_lines(store: JobStore) -> list[str]:
    job = store.job()
    counts = store.counts()
    total = sum(counts.values())
    lines = [
        f"job:        {job['name']}   status={job['status']}",
        f"template:   {job['template_path']}  (sha {job['template_sha']})",
        f"xlsx:       {job['xlsx_path']}  sheet={job['sheet'] or '-'}",
        f"from:       {job['from_name'] + ' ' if job['from_name'] else ''}<{job['from_addr']}>   reply-to: {job['reply_to'] or '-'}",
        f"config set: {job['config_set'] or '-'}",
        f"created:    {job['created_at']}   updated: {job['updated_at']}",
        f"recipients: {total}",
    ]
    for st in RECIPIENT_STATUSES:
        if counts.get(st):
            lines.append(f"  {st:<14}{counts[st]:>8}")
    eng = store.engagement_counts()
    if eng["opens"] or eng["clicks"]:
        lines.append(f"engagement: opened {eng['opened']} (opens {eng['opens']})   "
                     f"clicked {eng['clicked']} (clicks {eng['clicks']})")
    if job["last_error"]:
        lines.append(f"last error: {job['last_error']}")
    return lines


def export(store: JobStore, out: str | Path) -> Path:
    out = Path(out)
    rows = store.all_recipients()
    eng = store.engagement_by_message()
    if out.suffix.lower() == ".csv":
        with out.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(COLUMNS + ENGAGEMENT_COLUMNS)
            for r in rows:
                w.writerow([r[c] for c in COLUMNS] + _engagement_row(eng, r))
        return out

    wb = Workbook()
    ws = wb.active
    ws.title = "summary"
    for line in summary_lines(store):
        ws.append([line])
    ws["A1"].font = Font(bold=True)
    ws.column_dimensions["A"].width = 90

    ws2 = wb.create_sheet("recipients")
    param_keys: list[str] = []
    for r in rows:
        for k in json.loads(r["params_json"]).keys():
            if k != "email" and k not in param_keys:
                param_keys.append(k)
    header = list(COLUMNS) + list(ENGAGEMENT_COLUMNS) + param_keys
    ws2.append(header)
    for c in ws2[1]:
        c.font = Font(bold=True)
    for r in rows:
        params = json.loads(r["params_json"])
        ws2.append([r[c] for c in COLUMNS] + _engagement_row(eng, r)
                   + [params.get(k, "") for k in param_keys])
    for i, h in enumerate(header, start=1):
        ws2.column_dimensions[get_column_letter(i)].width = max(12, min(50, len(h) + 6))
    ws2.freeze_panes = "A2"
    ws2.auto_filter.ref = ws2.dimensions
    wb.save(out)
    return out
