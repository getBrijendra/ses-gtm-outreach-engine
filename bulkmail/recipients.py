"""Load recipients from an .xlsx sheet.

Row 1 is the header. A column that normalises to ``email`` is required; every
other column becomes a template parameter under its normalised name
(``"First Name "`` -> ``first_name``). The source workbook is opened read-only
and never written.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook

EMAIL_HEADER_ALIASES = {"email", "e_mail", "email_address", "e_mail_address", "mail", "email_id", "emailid"}
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-']+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def normalise_header(name) -> str:
    s = str(name if name is not None else "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s


def is_valid_email(addr: str) -> bool:
    if not addr or len(addr) > 254 or ".." in addr:
        return False
    return bool(EMAIL_RE.match(addr))


_MOJIBAKE_RE = re.compile(r"[ÃÂÄÅâð]")


def _fix_mojibake(s: str) -> str:
    """Undo UTF-8 read as cp1252 (Apollo exports: 'OctaneÂ®' -> 'Octane®')."""
    if not _MOJIBAKE_RE.search(s):
        return s
    try:
        return s.encode("cp1252").decode("utf-8")
    except UnicodeError:
        return s


def _cell_value(v):
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.isoformat(sep=" ", timespec="minutes")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return _fix_mojibake(v.strip()) if isinstance(v, str) else v


@dataclass
class Recipient:
    row_no: int                     # 1-based Excel row number
    email: str                      # normalised (stripped, lowercase)
    params: dict = field(default_factory=dict)
    problem: str = ""               # "" | "invalid" | "duplicate" | "empty"


@dataclass
class LoadResult:
    recipients: list                # every non-empty row, problems flagged
    columns: list                   # normalised param columns (excluding email)
    sheet: str

    @property
    def valid(self):
        return [r for r in self.recipients if not r.problem]


def load_recipients(xlsx_path: str | Path, sheet: str | None = None) -> LoadResult:
    path = Path(xlsx_path)
    if not path.is_file():
        raise FileNotFoundError(path)
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb[sheet] if sheet else wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        try:
            header_raw = next(rows)
        except StopIteration:
            raise ValueError(f"{path.name}: sheet '{ws.title}' is empty")
        headers = [normalise_header(h) for h in header_raw]
        headers = ["email" if h in EMAIL_HEADER_ALIASES else h for h in headers]
        if "email" not in headers:
            raise ValueError(
                f"{path.name}: no 'email' column in sheet '{ws.title}' "
                f"(found: {', '.join(h for h in headers if h) or 'nothing'})"
            )
        email_idx = headers.index("email")
        param_cols = [(i, h) for i, h in enumerate(headers) if h and i != email_idx]
        # duplicate param headers would silently overwrite each other
        seen_hdr = set()
        for _, h in param_cols:
            if h in seen_hdr:
                raise ValueError(f"{path.name}: duplicate column '{h}' after normalisation")
            seen_hdr.add(h)

        out: list[Recipient] = []
        seen_emails: set[str] = set()
        for row_no, row in enumerate(rows, start=2):
            if row is None or all(v is None or str(v).strip() == "" for v in row):
                continue
            raw_email = row[email_idx] if email_idx < len(row) else None
            email = str(raw_email or "").strip().lower()
            params = {h: _cell_value(row[i]) if i < len(row) else "" for i, h in param_cols}
            params["email"] = email
            rec = Recipient(row_no=row_no, email=email, params=params)
            if not email:
                rec.problem = "empty"
            elif not is_valid_email(email):
                rec.problem = "invalid"
            elif email in seen_emails:
                rec.problem = "duplicate"
            else:
                seen_emails.add(email)
            out.append(rec)
        return LoadResult(recipients=out, columns=[h for _, h in param_cols], sheet=ws.title)
    finally:
        wb.close()
