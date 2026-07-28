"""Shared test fixtures: temp jobs dir, fake SES/SQS clients, tiny xlsx builder."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from botocore.exceptions import ClientError  # noqa: E402

from bulkmail import config  # noqa: E402


def isolate_jobs_dir():
    """Point JOBS_DIR / SUPPRESSION_DB at a fresh temp dir for one test."""
    tmp = Path(tempfile.mkdtemp(prefix="bulkmail-test-"))
    config.JOBS_DIR = tmp
    config.SUPPRESSION_DB = tmp / "suppression.sqlite3"
    return tmp


def write_xlsx(path: Path, header, rows):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(list(header))
    for r in rows:
        ws.append(list(r))
    wb.save(path)
    return path


def write_template(path: Path, subject="Hi {{ first_name }}", body="<p>Hello {{ first_name }} from {{ product }}</p>",
                   preheader=None):
    fm = f"subject: {subject}\n"
    if preheader:
        fm += f"preheader: {preheader}\n"
    path.write_text(fm + "---\n" + body, encoding="utf-8")
    return path


def client_error(code, message="boom"):
    return ClientError({"Error": {"Code": code, "Message": message}}, "SendEmail")


class FakeSES:
    """Records send_email calls; ``script`` maps call index -> exception to raise."""

    def __init__(self, script=None, quota=None, fail_for=None):
        self.calls = []
        self.script = script or {}
        self.fail_for = fail_for or {}          # to-address -> exception
        self.quota = quota or {"MaxSendRate": 50.0, "Max24HourSend": 50000.0, "SentLast24Hours": 0.0}
        self._lock = threading.Lock()

    def get_account(self):
        return {"SendQuota": dict(self.quota), "ProductionAccessEnabled": True, "SendingEnabled": True}

    def send_email(self, **kwargs):
        with self._lock:
            idx = len(self.calls)
            self.calls.append(kwargs)
        raw = kwargs["Content"]["Raw"]["Data"].decode("utf-8", "replace")
        to = next((l.split(":", 1)[1].strip() for l in raw.splitlines() if l.lower().startswith("to:")), "")
        exc = self.script.pop(idx, None) or self.fail_for.get(to)
        if exc:
            raise exc
        return {"MessageId": f"msg-{uuid.uuid4().hex[:12]}"}


class FakeSQS:
    def __init__(self, bodies):
        self.pending = [{"MessageId": f"m{i}", "ReceiptHandle": f"rh{i}", "Body": b}
                        for i, b in enumerate(bodies)]
        self.deleted = []

    def receive_message(self, **kw):
        batch, self.pending = self.pending[:10], self.pending[10:]
        return {"Messages": batch} if batch else {}

    def delete_message_batch(self, QueueUrl, Entries):
        self.deleted.extend(e["Id"] for e in Entries)
        return {"Successful": Entries}


def ses_event(event_type, message_id, to, *, job=None, rid=None, bounce_type=None,
              bounce_sub="General", feedback="abuse"):
    mail = {"messageId": message_id, "destination": [to], "tags": {}}
    if job:
        mail["tags"]["job"] = [job]
    if rid is not None:
        mail["tags"]["rid"] = [str(rid)]
    ev = {"eventType": event_type, "mail": mail}
    if event_type == "Bounce":
        ev["bounce"] = {"bounceType": bounce_type or "Permanent", "bounceSubType": bounce_sub,
                        "bouncedRecipients": [{"emailAddress": to}]}
    elif event_type == "Complaint":
        ev["complaint"] = {"complaintFeedbackType": feedback,
                           "complainedRecipients": [{"emailAddress": to}]}
    elif event_type == "Delivery":
        ev["delivery"] = {"smtpResponse": "250 OK"}
    elif event_type == "DeliveryDelay":
        ev["deliveryDelay"] = {"delayType": "MailboxFull"}
    elif event_type == "Open":
        ev["open"] = {"userAgent": "Mozilla/5.0", "ipAddress": "203.0.113.1"}
    elif event_type == "Click":
        ev["click"] = {"link": "https://example.com/demo", "userAgent": "Mozilla/5.0"}
    return json.dumps({"Type": "Notification", "Message": json.dumps(ev)})
