"""End-to-end flows through the CLI with fake SES / SQS clients."""
from __future__ import annotations

import contextlib
import io
import unittest
from pathlib import Path
from unittest import mock

from . import helpers as H
from bulkmail import cli
from bulkmail.events import EventApplier, poll_queue
from bulkmail.store import JobStore
from bulkmail.suppression import Suppression


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            cli.main(list(argv))
            code = 0
        except SystemExit as e:
            code = e.code or 0
    return code, out.getvalue()


class FlowBase(unittest.TestCase):
    def setUp(self):
        self.tmp = H.isolate_jobs_dir()
        self.xlsx = H.write_xlsx(self.tmp / "r.xlsx", ["Email", "First Name", "Product"],
                                 [(f"u{i}@example.com", f"U{i}", "P") for i in range(1, 11)])
        self.tpl = H.write_template(self.tmp / "t.html")
        self.common = ["--from-domain", "mail.example.com", "--from-name", "T", "--reply-to", "me@gmail.com"]
        self.ses = H.FakeSES()
        self._p = mock.patch.object(cli, "_ses_client", lambda: self.ses)
        self._p.start()
        self.addCleanup(self._p.stop)

    def create(self, name="j", **kw):
        code, out = run("create", "--job", name, "--xlsx", str(self.xlsx), "--template", str(self.tpl), *self.common)
        self.assertEqual(code, 0, out)
        return out

    def counts(self, name="j"):
        with JobStore(name) as st:
            return st.counts(), st.job()["status"]


class SendFlowTests(FlowBase):
    def test_create_and_full_send(self):
        out = self.create()
        self.assertIn("pending             10", out)
        code, out = run("send", "--job", "j", "--workers", "3")
        self.assertEqual(code, 0, out)
        counts, status = self.counts()
        self.assertEqual((counts.get("sent"), status), (10, "completed"))
        self.assertEqual(len(self.ses.calls), 10)
        with JobStore("j") as st:
            ids = {r["message_id"] for r in st.all_recipients()}
        self.assertEqual(len(ids), 10)                      # every row has its own message id
        # second run is a no-op
        code, out = run("send", "--job", "j")
        self.assertEqual(len(self.ses.calls), 10)

    def test_limit_then_resume_without_duplicates(self):
        self.create()
        run("send", "--job", "j", "--limit", "4")
        counts, status = self.counts()
        self.assertEqual((counts["sent"], counts["pending"], status), (4, 6, "paused"))
        run("send", "--job", "j")
        counts, status = self.counts()
        self.assertEqual((counts["sent"], status), (10, "completed"))
        self.assertEqual(len(self.ses.calls), 10)

    def test_daily_cap_stops_and_resumes(self):
        self.create()
        code, out = run("send", "--job", "j", "--daily-cap", "3")
        self.assertIn("24h send budget used", out)
        counts, status = self.counts()
        self.assertEqual((counts["sent"], counts["pending"], status), (3, 7, "quota_exhausted"))
        run("send", "--job", "j")
        self.assertEqual(self.counts()[1], "completed")

    def test_quota_exhausted_at_start(self):
        self.create()
        self.ses.quota = {"MaxSendRate": 1, "Max24HourSend": 200, "SentLast24Hours": 200}
        code, out = run("send", "--job", "j")
        self.assertIn("quota exhausted", out)
        self.assertEqual(len(self.ses.calls), 0)
        self.assertEqual(self.counts()[1], "quota_exhausted")

    def test_per_recipient_failure_recorded(self):
        self.create()
        self.ses.fail_for["u3@example.com"] = H.client_error("MessageRejected", "Email address is not verified")
        run("send", "--job", "j")
        counts, status = self.counts()
        self.assertEqual((counts["sent"], counts["failed"], status), (9, 1, "completed"))
        code, out = run("status", "--job", "j", "--errors")
        self.assertIn("u3@example.com", out)
        # reset failed -> pending and resend
        self.ses.fail_for.clear()
        run("reset", "--job", "j", "--from-status", "failed")
        run("send", "--job", "j")
        self.assertEqual(self.counts()[0].get("sent"), 10)

    def test_fatal_error_aborts_and_rows_stay_pending(self):
        self.create()
        self.ses.script = {2: H.client_error("AccountSuspendedException", "suspended")}
        code, out = run("send", "--job", "j", "--workers", "1")
        self.assertEqual(code, 1)
        self.assertIn("ABORTED", out)
        counts, status = self.counts()
        self.assertEqual(status, "aborted")
        self.assertEqual(counts["sent"] + counts["pending"], 10)
        self.assertGreaterEqual(counts["pending"], 7)

    def test_inflight_rows_need_flag(self):
        self.create()
        with JobStore("j") as st:
            st.mark_sending(1)                               # simulate a hard kill mid-send
        code, out = run("send", "--job", "j")
        self.assertIn("stuck in 'sending'", out)
        self.assertEqual(len(self.ses.calls), 9)
        run("send", "--job", "j", "--retry-inflight")
        self.assertEqual(len(self.ses.calls), 10)
        self.assertEqual(self.counts()[1], "completed")

    def test_suppressed_and_dry_run(self):
        with Suppression() as s:
            s.add("u2@example.com", "manual")
        out = self.create()
        self.assertIn("suppressed           1", out)
        code, out = run("send", "--job", "j", "--dry-run")
        self.assertIn("9 rows render fine", out)
        self.assertEqual(len(self.ses.calls), 0)

    def test_send_test_and_report(self):
        self.create()
        code, out = run("send-test", "--job", "j", "--to", "me@gmail.com", "--row", "3")
        self.assertEqual(code, 0, out)
        self.assertIn("[TEST] Hi U2", self.ses.calls[0]["Content"]["Raw"]["Data"].decode())
        self.assertEqual(self.counts()[0].get("pending"), 10)   # job untouched
        out_x = self.tmp / "rep.xlsx"
        code, out = run("report", "--job", "j", "--out", str(out_x))
        self.assertTrue(out_x.exists())
        code, out = run("preview", "--job", "j", "--row", "2", "--out", str(self.tmp / "p.html"))
        self.assertIn("subject: Hi U1", out)

    def test_render_failed_rows(self):
        xlsx = H.write_xlsx(self.tmp / "r2.xlsx", ["Email", "First Name"],
                            [("a@example.com", "A"), ("b@example.com", "B")])
        code, out = run("create", "--job", "k", "--xlsx", str(xlsx), "--template", str(self.tpl), *self.common)
        self.assertEqual(code, 2)                                # no 'product' column at all
        code, out = run("create", "--job", "k", "--xlsx", str(xlsx), "--template", str(self.tpl),
                        "--param", "product=Global", *self.common)
        self.assertEqual(code, 0, out)
        run("send", "--job", "k")
        self.assertIn("from Global", self.ses.calls[0]["Content"]["Raw"]["Data"].decode())


class EventFlowTests(FlowBase):
    def test_events_update_statuses_and_suppression(self):
        self.create()
        run("send", "--job", "j")
        with JobStore("j") as st:
            recs = {r["email"]: r for r in st.all_recipients()}
        m = lambda e: recs[e]["message_id"]  # noqa: E731
        bodies = [
            H.ses_event("Send", m("u1@example.com"), "u1@example.com", job="j", rid=recs["u1@example.com"]["id"]),
            H.ses_event("Delivery", m("u1@example.com"), "u1@example.com"),
            H.ses_event("Bounce", m("u2@example.com"), "u2@example.com", job="j", rid=recs["u2@example.com"]["id"]),
            H.ses_event("Bounce", m("u3@example.com"), "u3@example.com", bounce_type="Transient", bounce_sub="MailboxFull"),
            H.ses_event("Complaint", m("u4@example.com"), "u4@example.com"),
            H.ses_event("Delivery", m("u4@example.com"), "u4@example.com"),      # must not downgrade complaint
            H.ses_event("Delivery", "unknown-msg", "zz@example.com"),
            '{"Type":"SubscriptionConfirmation","Message":"x"}',
            H.ses_event("Bounce", "lost-id", "u5@example.com", job="j", rid=recs["u5@example.com"]["id"]),  # rid only
        ]
        sqs = H.FakeSQS(bodies)
        applier = EventApplier()
        n = poll_queue(sqs, "q", applier, progress=lambda *_: None)
        applier.close()
        self.assertEqual(n, len(bodies))
        self.assertEqual(len(sqs.deleted), len(bodies))
        with JobStore("j") as st:
            recs = {r["email"]: r for r in st.all_recipients()}
            self.assertEqual(len(st.events_for(m("u1@example.com"))), 2)
        self.assertEqual(recs["u1@example.com"]["status"], "delivered")
        self.assertEqual(recs["u2@example.com"]["status"], "bounced")
        self.assertEqual(recs["u3@example.com"]["status"], "delayed")
        self.assertEqual(recs["u4@example.com"]["status"], "complained")
        self.assertEqual(recs["u5@example.com"]["status"], "sent")             # message id mismatch -> not applied
        self.assertEqual(recs["u6@example.com"]["status"], "sent")
        with Suppression() as s:
            self.assertEqual(s.all_emails(), {"u2@example.com", "u4@example.com", "u5@example.com"})
        self.assertEqual(applier.stats["orphan"], 2)

        # a new job now skips the suppressed addresses
        out = self.create("j2")
        self.assertIn("suppressed           3", out)
        code, out = run("suppress", "list")
        self.assertIn("u2@example.com", out)
        run("suppress", "remove", "u5@example.com")
        with Suppression() as s:
            self.assertFalse(s.contains("u5@example.com"))

    def test_open_click_events_are_engagement_only(self):
        self.create()
        run("send", "--job", "j")
        with JobStore("j") as st:
            recs = {r["email"]: r for r in st.all_recipients()}
        m = lambda e: recs[e]["message_id"]  # noqa: E731
        bodies = [
            H.ses_event("Delivery", m("u1@example.com"), "u1@example.com"),
            H.ses_event("Open", m("u1@example.com"), "u1@example.com"),
            H.ses_event("Open", m("u1@example.com"), "u1@example.com"),
            H.ses_event("Click", m("u1@example.com"), "u1@example.com"),
            H.ses_event("Open", m("u2@example.com"), "u2@example.com"),
        ]
        applier = EventApplier()
        poll_queue(H.FakeSQS(bodies), "q", applier, progress=lambda *_: None)
        applier.close()
        self.assertEqual(applier.stats["engagement"], 4)
        with JobStore("j") as st:
            recs = {r["email"]: r for r in st.all_recipients()}
            self.assertEqual(st.engagement_counts(),
                             {"opened": 2, "clicked": 1, "opens": 3, "clicks": 1})
            eng = st.engagement_by_message()
            self.assertEqual(eng[m("u1@example.com")]["opens"], 2)
            click = [e for e in st.events_for(m("u1@example.com")) if e["event_type"] == "Click"][0]
            self.assertEqual(click["sub_type"], "https://example.com/demo")
        self.assertEqual(recs["u1@example.com"]["status"], "delivered")       # unchanged by open/click
        self.assertEqual(recs["u2@example.com"]["status"], "sent")
        code, out = run("status")
        self.assertIn("opened=2", out)
        code, out = run("status", "--job", "j")
        self.assertIn("engagement: opened 2 (opens 3)   clicked 1 (clicks 1)", out)
        out_csv = self.tmp / "r.csv"
        run("report", "--job", "j", "--out", str(out_csv))
        self.assertIn("opens,clicks,first_open,first_click", out_csv.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
