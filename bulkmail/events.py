"""Drain SES events from SQS and update recipient statuses.

Flow: SES (configuration set event destination) -> SNS topic -> SQS queue.
Each SQS body is an SNS envelope whose ``Message`` is the SES event JSON.
Recipients are matched by ``mail.messageId`` first, then by the job/rid tags.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from .store import JobStore, list_jobs
from .suppression import Suppression

log = logging.getLogger("bulkmail.events")

# SES eventType -> (new recipient status | None, adds to suppression?)
_STATUS_MAP = {
    "Send": (None, False),
    "Delivery": ("delivered", False),
    "DeliveryDelay": ("delayed", False),
    "Reject": ("failed", False),
    "Complaint": ("complained", True),
    # engagement: recorded in the event table, never changes delivery status
    "Open": (None, False),
    "Click": (None, False),
    # Bounce handled separately (Permanent vs Transient)
}


@dataclass
class ParsedEvent:
    event_type: str
    sub_type: str | None
    message_id: str
    job: str | None
    rid: int | None
    recipients: list
    raw: dict


def parse_ses_event(body: str) -> ParsedEvent | None:
    """SQS body -> ParsedEvent (or None for non-SES messages, e.g. subscription confirmations)."""
    try:
        outer = json.loads(body)
    except json.JSONDecodeError:
        return None
    # Raw message delivery off (default): SNS envelope with "Message"; on: SES event directly.
    ev = outer
    if isinstance(outer, dict) and "Message" in outer and "eventType" not in outer:
        if outer.get("Type") == "SubscriptionConfirmation":
            return None
        try:
            ev = json.loads(outer["Message"])
        except (json.JSONDecodeError, TypeError):
            return None
    if not isinstance(ev, dict):
        return None
    event_type = ev.get("eventType") or ev.get("notificationType")
    if not event_type:
        return None
    mail = ev.get("mail", {}) or {}
    message_id = mail.get("messageId", "") or ""
    tags = mail.get("tags", {}) or {}
    job = (tags.get("job") or [None])[0]
    rid_raw = (tags.get("rid") or [None])[0]
    rid = int(rid_raw) if rid_raw and str(rid_raw).isdigit() else None

    sub_type = None
    recipients = [r for r in (mail.get("destination") or [])]
    if event_type == "Bounce":
        b = ev.get("bounce", {}) or {}
        sub_type = f"{b.get('bounceType', '?')}/{b.get('bounceSubType', '?')}"
        recipients = [r.get("emailAddress") for r in b.get("bouncedRecipients", []) if r.get("emailAddress")] or recipients
    elif event_type == "Complaint":
        c = ev.get("complaint", {}) or {}
        sub_type = c.get("complaintFeedbackType") or c.get("complaintSubType") or "complaint"
        recipients = [r.get("emailAddress") for r in c.get("complainedRecipients", []) if r.get("emailAddress")] or recipients
    elif event_type == "DeliveryDelay":
        sub_type = (ev.get("deliveryDelay", {}) or {}).get("delayType")
    elif event_type == "Reject":
        sub_type = (ev.get("reject", {}) or {}).get("reason")
    elif event_type == "Open":
        sub_type = ((ev.get("open", {}) or {}).get("userAgent") or "")[:120] or None
    elif event_type == "Click":
        sub_type = ((ev.get("click", {}) or {}).get("link") or "")[:500] or None
    elif event_type == "Delivery":
        sub_type = (ev.get("delivery", {}) or {}).get("smtpResponse", "")[:120] or None
    return ParsedEvent(event_type, sub_type, message_id, job, rid, recipients, ev)


def status_for(ev: ParsedEvent):
    """-> (new_status | None, suppress_reason | None). A bounce/complaint never downgrades."""
    if ev.event_type == "Bounce":
        if (ev.sub_type or "").startswith("Permanent"):
            return "bounced", f"bounce:{ev.sub_type}"
        return "delayed", None
    return _STATUS_MAP.get(ev.event_type, (None, False))[0], (
        f"complaint:{ev.sub_type}" if ev.event_type == "Complaint" else None)


ENGAGEMENT_EVENTS = ("Open", "Click")

# statuses that must not be overwritten by a later, weaker event (e.g. a
# Delivery arriving after a Complaint)
_TERMINAL = {"bounced", "complained"}
_RANK = {"sent": 0, "delayed": 1, "delivered": 2, "failed": 2, "bounced": 3, "complained": 4}


def _should_update(current: str, new: str | None) -> bool:
    if new is None:
        return False
    if current in _TERMINAL and new not in _TERMINAL:
        return False
    return _RANK.get(new, 0) >= _RANK.get(current, 0) or current == "sending"


class EventApplier:
    """Routes parsed events to the right job DB (opened lazily) + suppression."""

    def __init__(self, job_filter: str | None = None, suppression: Suppression | None = None):
        self.job_filter = job_filter
        self.suppression = suppression or Suppression()
        self._stores: dict[str, JobStore] = {}
        self.stats = {"applied": 0, "orphan": 0, "ignored": 0, "suppressed": 0, "engagement": 0}

    def close(self):
        for s in self._stores.values():
            s.close()
        self.suppression.close()

    def _store(self, name: str) -> JobStore | None:
        if name not in self._stores:
            try:
                self._stores[name] = JobStore(name)
            except FileNotFoundError:
                return None
        return self._stores[name]

    def _candidates(self, ev: ParsedEvent):
        if self.job_filter:
            return [self.job_filter]
        if ev.job:
            return [ev.job] + [j for j in list_jobs() if j != ev.job]
        return list_jobs()

    def apply(self, ev: ParsedEvent) -> bool:
        new_status, suppress_reason = status_for(ev)
        for job in self._candidates(ev):
            store = self._store(job)
            if store is None:
                continue
            rec = store.find_by_message_id(ev.message_id) if ev.message_id else None
            if rec is None and ev.rid is not None and ev.job == job:
                rec = store.get_recipient(rid=ev.rid)
                if rec is not None and rec["message_id"] and rec["message_id"] != ev.message_id:
                    rec = None
            if rec is None:
                continue
            update = new_status if _should_update(rec["status"], new_status) else None
            store.apply_event(rec["id"], update, ev.message_id, ev.event_type, ev.sub_type, ev.raw)
            if ev.event_type in ENGAGEMENT_EVENTS:
                self.stats["engagement"] += 1
            else:
                self.stats["applied" if update else "ignored"] += 1
            if suppress_reason:
                for addr in (ev.recipients or [rec["email"]]):
                    if self.suppression.add(addr, suppress_reason, job, ev.message_id):
                        self.stats["suppressed"] += 1
            return True
        # nothing matched: keep an audit trail in the first/filtered job if any
        self.stats["orphan"] += 1
        if suppress_reason:
            for addr in ev.recipients:
                if self.suppression.add(addr, suppress_reason, None, ev.message_id):
                    self.stats["suppressed"] += 1
        target = self._store(self.job_filter) if self.job_filter else None
        if target is not None:
            target.record_orphan_event(ev.message_id, ev.event_type, ev.sub_type, ev.raw)
        return False


def poll_queue(sqs, queue_url: str, applier: EventApplier, *, follow: bool = False,
               max_empty: int = 2, wait_seconds: int = 20, progress=print) -> int:
    """Receive/apply/delete until the queue is empty ``max_empty`` times in a row
    (or forever with ``follow``). Returns the number of SQS messages processed."""
    processed = 0
    empty_polls = 0
    while True:
        resp = sqs.receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=wait_seconds,
            VisibilityTimeout=60,
        )
        msgs = resp.get("Messages", [])
        if not msgs:
            empty_polls += 1
            if not follow and empty_polls >= max_empty:
                break
            continue
        empty_polls = 0
        done = []
        for m in msgs:
            try:
                ev = parse_ses_event(m.get("Body", ""))
                if ev is not None:
                    applier.apply(ev)
                    log.info("%s %s %s -> %s", ev.event_type, ev.sub_type or "", ev.message_id[:12],
                             ",".join(ev.recipients))
                done.append({"Id": m["MessageId"], "ReceiptHandle": m["ReceiptHandle"]})
            except Exception:                       # keep the message for a retry
                log.exception("failed to apply event; leaving it on the queue")
        if done:
            sqs.delete_message_batch(QueueUrl=queue_url, Entries=done)
            processed += len(done)
            progress(f"  processed {processed} events  {applier.stats}")
    return processed
