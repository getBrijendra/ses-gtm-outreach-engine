"""Read-side helpers for the dashboard: job DBs -> pandas frames + metrics.

No Streamlit imports here so it can be used (and tested) on its own.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent          # 
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bulkmail.store import SENT_LIKE, JobStore, list_jobs  # noqa: E402
from bulkmail.suppression import Suppression  # noqa: E402

# recipient params worth showing next to the address (others stay in params_json)
PARAM_COLUMNS = ("first_name", "last_name", "title", "company_name")

# SES eventType -> key of its detail object in the event JSON (holds `timestamp`)
_DETAIL_KEY = {"Send": "send", "Delivery": "delivery", "DeliveryDelay": "deliveryDelay",
               "Bounce": "bounce", "Complaint": "complaint", "Reject": "reject",
               "Open": "open", "Click": "click"}

# ordered: first match wins
_BOUNCE_REASONS = [
    ("DMARC policy failure", re.compile(r"dmarc", re.I)),
    ("On SES suppression list", re.compile(r"OnAccountSuppressionList|suppression", re.I)),
    ("Mailbox does not exist", re.compile(r"5\.1\.1|5\.1\.10|does not exist|unknown user|user unknown|"
                                          r"no such user|recipient not found|NoEmail|invalid recipient|unknown address|"
                                          r"5\.4\.1 Recipient address rejected|5\.2\.1|inactive", re.I)),
    ("Mailbox full", re.compile(r"MailboxFull|mailbox full|quota|5\.2\.2", re.I)),
    ("Blocked / spam filter", re.compile(r"spam|block|blacklist|denied|reputation|5\.7\.|policy|"
                                         r"TRANSPORT\.RULES|reject", re.I)),
]


def jobs() -> list[str]:
    return list_jobs()


def newest_job() -> str | None:
    """Most recently created job (by job.created_at)."""
    best = (None, "")
    for name in jobs():
        try:
            with JobStore(name) as st:
                created = st.job()["created_at"]
        except Exception:
            continue
        if created > best[1]:
            best = (name, created)
    return best[0]


# Security gateways (Microsoft Defender Safe Links, Mimecast, Proofpoint, ...) fetch
# every image and link seconds after delivery to scan them. Those hits look like
# opens and clicks. Some re-scan ("detonate") links a few minutes later, from
# data-centre IPs. A person rarely opens within 10 minutes of a cold send, so
# hits inside that window count as scanners; a real early reader is the rare loss.
SCANNER_WINDOW_S = 600
_SCANNER_UA = re.compile(r"python|curl|wget|bot|spider|crawl|Go-http|Java/|okhttp|HeadlessChrome|"
                         r"axios|node-fetch|libwww|scan|Trident/|Windows NT 6\.[0-3]|MSIE ", re.I)
_CHROME = re.compile(r"Chrome/(\d+)")
MIN_REAL_CHROME = 120          # scanners pin old builds (109, 42, ...); people auto-update


def is_scanner(event: str, seconds_after_send: float | None, user_agent: str | None) -> bool:
    """Heuristic: is this Open/Click a security scanner rather than a person?"""
    if event not in ("Open", "Click"):
        return False
    if seconds_after_send is not None and seconds_after_send < SCANNER_WINDOW_S:
        return True
    ua = user_agent or ""
    if _SCANNER_UA.search(ua):
        return True
    m = _CHROME.search(ua)
    return bool(m and int(m.group(1)) < MIN_REAL_CHROME and "Edg/" not in ua)


def classify_bounce(sub_type: str | None, diagnostic: str | None) -> str:
    text = f"{sub_type or ''} {diagnostic or ''}"
    for label, rx in _BOUNCE_REASONS:
        if rx.search(text):
            return label
    return "Other"


def _event_row(r) -> dict:
    raw = json.loads(r["raw_json"] or "{}")
    et = r["event_type"]
    detail = raw.get(_DETAIL_KEY.get(et, ""), {}) or {}
    when = detail.get("timestamp") or (raw.get("mail") or {}).get("timestamp") or r["ts"]
    diag = None
    if et == "Bounce":
        rec = (detail.get("bouncedRecipients") or [{}])[0]
        diag = rec.get("diagnosticCode") or rec.get("status")
    elif et == "DeliveryDelay":
        rec = (detail.get("delayedRecipients") or [{}])[0]
        diag = rec.get("diagnosticCode")
    return {"message_id": r["message_id"], "event": et, "detail": r["sub_type"],
            "diagnostic": diag, "time": when, "received": r["ts"],
            "sent": (raw.get("mail") or {}).get("timestamp"),
            "user_agent": detail.get("userAgent"), "ip": detail.get("ipAddress")}


def load_job(name: str) -> dict:
    """-> {job: dict, recipients: DataFrame, events: DataFrame}"""
    with JobStore(name) as st:
        job = dict(st.job())
        rec_rows = st.all_recipients()
        ev_rows = st.conn.execute("SELECT * FROM event ORDER BY id").fetchall()

    recs = []
    for r in rec_rows:
        params = json.loads(r["params_json"] or "{}")
        row = {k: r[k] for k in ("id", "row_no", "email", "status", "message_id", "error",
                                 "attempts", "sent_at")}
        for k in PARAM_COLUMNS:
            row[k] = params.get(k, "")
        recs.append(row)
    rdf = pd.DataFrame(recs, columns=["id", "row_no", "email", "status", "message_id", "error",
                                      "attempts", "sent_at", *PARAM_COLUMNS])

    edf = pd.DataFrame([_event_row(r) for r in ev_rows],
                       columns=["message_id", "event", "detail", "diagnostic", "time", "received",
                                "sent", "user_agent", "ip"])
    edf["time"] = pd.to_datetime(edf["time"], utc=True, errors="coerce", format="ISO8601")
    sent = pd.to_datetime(edf["sent"], utc=True, errors="coerce", format="ISO8601")
    edf["after_send_s"] = (edf["time"] - sent).dt.total_seconds()
    edf["scanner"] = [is_scanner(e, None if pd.isna(t) else t, u)
                      for e, t, u in zip(edf["event"], edf["after_send_s"], edf["user_agent"])]
    if not edf.empty:
        edf = edf.merge(rdf[["message_id", "email"]], on="message_id", how="left")
    else:
        edf["email"] = pd.Series(dtype=str)

    # per-recipient engagement + delivery facts from the event log
    # opens/clicks = people; scanner_* = security-gateway prefetches
    oc = edf[edf["event"].isin(["Open", "Click"])]
    for cols, part in ((("opens", "clicks"), oc[~oc["scanner"]]),
                       (("scanner_opens", "scanner_clicks"), oc[oc["scanner"]])):
        eng = part.groupby(["message_id", "event"]).size().unstack(fill_value=0)
        eng = eng.reindex(columns=["Open", "Click"], fill_value=0)
        eng.columns = list(cols)
        rdf = rdf.merge(eng, left_on="message_id", right_index=True, how="left")
        rdf[list(cols)] = rdf[list(cols)].fillna(0).astype(int)

    bounces = edf[edf["event"] == "Bounce"].drop_duplicates("message_id", keep="last")
    reason = {m: classify_bounce(s, d) for m, s, d in
              zip(bounces["message_id"], bounces["detail"], bounces["diagnostic"])}
    rdf["bounce_reason"] = rdf["message_id"].map(reason).fillna("")
    return {"job": job, "recipients": rdf, "events": edf}


def metrics(data: dict) -> dict:
    rdf, edf = data["recipients"], data["events"]
    status = rdf["status"].value_counts().to_dict()
    sent = int(rdf["status"].isin(SENT_LIKE).sum())
    own_ids = set(rdf["message_id"].dropna())
    delivered_ids = set(edf.loc[edf["event"] == "Delivery", "message_id"]) & own_ids
    delivered = len(delivered_ids) or int(status.get("delivered", 0))
    soft = edf[(edf["event"] == "Bounce") & edf["detail"].fillna("").str.startswith("Transient")]
    soft_undelivered = len(set(soft["message_id"]) - delivered_ids)
    opened = int((rdf["opens"] > 0).sum())
    clicked = int((rdf["clicks"] > 0).sum())

    def pct(n, d):
        return (100.0 * n / d) if d else 0.0

    return {
        "total": len(rdf), "pending": int(status.get("pending", 0)), "sent": sent,
        "delivered": delivered, "delivered_pct": pct(delivered, sent),
        "hard_bounced": int(status.get("bounced", 0)), "hard_bounced_pct": pct(status.get("bounced", 0), sent),
        "soft_bounced": soft_undelivered,
        "complained": int(status.get("complained", 0)), "complained_pct": pct(status.get("complained", 0), delivered),
        "failed": int(status.get("failed", 0)),
        "opened": opened, "opened_pct": pct(opened, delivered),
        "clicked": clicked, "clicked_pct": pct(clicked, delivered),
        "scanned": int(((rdf["scanner_opens"] + rdf["scanner_clicks"]) > 0).sum()),
        "tracked": bool(((edf["event"] == "Open") | (edf["event"] == "Click")).any()),
    }


def overview() -> pd.DataFrame:
    rows = []
    for name in jobs():
        try:
            d = load_job(name)
        except Exception as e:                       # a broken DB must not hide the others
            rows.append({"job": name, "status": f"error: {e}"})
            continue
        m = metrics(d)
        rows.append({
            "job": name, "status": d["job"]["status"], "created": d["job"]["created_at"][:16],
            "recipients": m["total"], "pending": m["pending"], "sent": m["sent"],
            "delivered": m["delivered"], "delivered %": round(m["delivered_pct"], 1),
            "hard bounced": m["hard_bounced"], "soft bounced": m["soft_bounced"],
            "complaints": m["complained"],
            "opened": m["opened"] if m["tracked"] else None,
            "open %": round(m["opened_pct"], 1) if m["tracked"] else None,
            "clicked": m["clicked"] if m["tracked"] else None,
            "click %": round(m["clicked_pct"], 1) if m["tracked"] else None,
            "scanner hits": m["scanned"] if m["tracked"] else None,
        })
    return pd.DataFrame(rows)


def suppression() -> pd.DataFrame:
    with Suppression() as s:
        rows = [dict(r) for r in s.rows()]
    return pd.DataFrame(rows)


def list_files(folder: Path, patterns: tuple[str, ...]) -> list[str]:
    """Paths relative to ``folder`` (what the CLI resolves against)."""
    out = []
    for pat in patterns:
        out += [p.relative_to(folder).as_posix() for p in folder.rglob(pat)
                if not p.name.endswith(".preview.html")]
    return sorted(set(out))
