"""Unit tests: templates, recipients, throttle, sender, events. No AWS calls."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from jinja2 import UndefinedError

from . import helpers as H
from bulkmail.recipients import is_valid_email, load_recipients, normalise_header
from bulkmail.sender import FatalSendError, SesSender, build_mime
from bulkmail.templates import TemplateFormatError, TemplateRenderer, html_to_text, parse_template
from bulkmail.throttle import DailyBudget, TokenBucket, compute_limits
from bulkmail.events import parse_ses_event, status_for


class TemplateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_front_matter_and_render(self):
        p = H.write_template(self.tmp / "t.html", preheader="pre {{ product }}")
        parsed = parse_template(p)
        self.assertEqual(parsed.subject_src, "Hi {{ first_name }}")
        r = TemplateRenderer(parsed).render({"first_name": "Asha", "product": "X"})
        self.assertEqual(r.subject, "Hi Asha")
        self.assertIn("Hello Asha from X", r.html)
        self.assertIn("pre X", r.html)                 # preheader injected
        self.assertIn("Hello Asha from X", r.text)

    def test_front_matter_without_separator(self):
        p = self.tmp / "t.html"
        p.write_text("subject: S {{ a }}\n\n<p>{{ a }}</p>", encoding="utf-8")
        r = TemplateRenderer(parse_template(p)).render({"a": "1"})
        self.assertEqual((r.subject, r.html.strip()), ("S 1", "<p>1</p>"))

    def test_missing_subject_rejected(self):
        p = self.tmp / "t.html"
        p.write_text("<p>no subject</p>", encoding="utf-8")
        with self.assertRaises(TemplateFormatError):
            parse_template(p)

    def test_missing_param_is_an_error(self):
        p = H.write_template(self.tmp / "t.html")
        with self.assertRaises(UndefinedError):
            TemplateRenderer(parse_template(p)).render({"first_name": "A"})   # no product

    def test_default_filter_works(self):
        p = H.write_template(self.tmp / "t.html", subject="Hi {{ first_name | default('there') }}",
                             body="<p>{{ product }}</p>")
        r = TemplateRenderer(parse_template(p)).render({"product": "P"})
        self.assertEqual(r.subject, "Hi there")

    def test_html_to_text(self):
        t = html_to_text("<html><head><style>x{}</style></head><body><h1>T</h1><p>a &amp; b</p>"
                         "<a href='http://x'>link</a></body></html>")
        self.assertEqual(t, "T\n\na & b\nlink (http://x)\n")


class RecipientTests(unittest.TestCase):
    def test_headers_and_problems(self):
        tmp = Path(tempfile.mkdtemp())
        p = H.write_xlsx(tmp / "r.xlsx", ["E-Mail ", "First Name", "Amount"],
                         [("A@X.com", "Asha", 10.0), ("bad", "B", 1), ("a@x.com", "Dup", 2),
                          ("", "", ""), (None, "Empty", 3), ("c@y.org", "C", 2.5)])
        res = load_recipients(p)
        self.assertEqual(res.columns, ["first_name", "amount"])
        self.assertEqual([r.problem for r in res.recipients], ["", "invalid", "duplicate", "empty", ""])
        self.assertEqual(res.recipients[0].email, "a@x.com")
        self.assertEqual(res.recipients[0].params, {"first_name": "Asha", "amount": 10, "email": "a@x.com"})
        self.assertEqual(res.recipients[-1].params["amount"], 2.5)
        self.assertEqual([r.email for r in res.valid], ["a@x.com", "c@y.org"])

    def test_no_email_column(self):
        tmp = Path(tempfile.mkdtemp())
        p = H.write_xlsx(tmp / "r.xlsx", ["Name"], [("x",)])
        with self.assertRaisesRegex(ValueError, "no 'email' column"):
            load_recipients(p)

    def test_misc(self):
        self.assertEqual(normalise_header("  Login URL "), "login_url")
        self.assertTrue(is_valid_email("a.b+c@d-e.co"))
        self.assertFalse(is_valid_email("a..b@x.com"))
        self.assertFalse(is_valid_email("a@b"))


class ThrottleTests(unittest.TestCase):
    def test_token_bucket_paces(self):
        clock = [0.0]
        slept = []

        def sleep(s):
            slept.append(s); clock[0] += s

        b = TokenBucket(2.0, burst=1, clock=lambda: clock[0], sleep=sleep)
        for _ in range(5):
            b.acquire()
        self.assertAlmostEqual(sum(slept), 2.0, places=3)    # 4 waits of 0.5s

    def test_budget(self):
        d = DailyBudget(2)
        self.assertTrue(d.take()); self.assertTrue(d.take()); self.assertFalse(d.take())
        d.give_back(); self.assertTrue(d.take())

    def test_compute_limits(self):
        q = {"MaxSendRate": 14.0, "Max24HourSend": 50000.0, "SentLast24Hours": 1000.0}
        rate, rem = compute_limits(q, rate_override=None, daily_cap=None, rate_factor=0.8)
        self.assertAlmostEqual(rate, 11.2)
        self.assertEqual(rem, 50000 - 1000 - 500)
        rate, rem = compute_limits(q, rate_override=100, daily_cap=10, rate_factor=0.8)
        self.assertEqual((rate, rem), (14.0, 10))
        self.assertEqual(compute_limits({"MaxSendRate": 1, "Max24HourSend": 200, "SentLast24Hours": 200},
                                        rate_override=None, daily_cap=None, rate_factor=1)[1], 0)


class SenderTests(unittest.TestCase):
    def _msg(self):
        return build_mime(from_addr="noreply@m.example.com", from_name="Team", to_addr="a@x.com",
                          reply_to="me@gmail.com", subject="S", html="<p>h</p>", text="h\n",
                          unsubscribe_mailto="me@gmail.com")

    def test_mime_headers(self):
        m = self._msg()
        self.assertEqual(m["From"], "Team <noreply@m.example.com>")
        self.assertEqual(m["Reply-To"], "me@gmail.com")
        self.assertEqual(m["List-Unsubscribe"], "<mailto:me@gmail.com?subject=unsubscribe>")
        self.assertEqual(m.get_content_type(), "multipart/alternative")
        self.assertEqual([p.get_content_type() for p in m.iter_parts()], ["text/plain", "text/html"])

    def test_retry_then_success(self):
        ses = H.FakeSES(script={0: H.client_error("Throttling"), 1: H.client_error("TooManyRequestsException")})
        s = SesSender(ses, config_set="cs", job_name="j", sleep=lambda _: None)
        r = s.send(self._msg(), 7)
        self.assertTrue(r.ok); self.assertEqual(len(ses.calls), 3)
        self.assertEqual(ses.calls[0]["ConfigurationSetName"], "cs")
        self.assertEqual(ses.calls[0]["EmailTags"], [{"Name": "job", "Value": "j"}, {"Name": "rid", "Value": "7"}])

    def test_per_recipient_failure(self):
        ses = H.FakeSES(script={0: H.client_error("MessageRejected", "Email address is not verified. a@x.com")})
        r = SesSender(ses, config_set=None, job_name="j", sleep=lambda _: None).send(self._msg(), 1)
        self.assertFalse(r.ok); self.assertEqual(r.error_code, "MessageRejected")

    def test_fatal(self):
        ses = H.FakeSES(script={0: H.client_error("AccountSuspendedException")})
        with self.assertRaises(FatalSendError):
            SesSender(ses, config_set=None, job_name="j", sleep=lambda _: None).send(self._msg(), 1)


class EventParseTests(unittest.TestCase):
    def test_bounce(self):
        ev = parse_ses_event(H.ses_event("Bounce", "mid1", "b@x.com", job="j", rid=3))
        self.assertEqual((ev.event_type, ev.message_id, ev.job, ev.rid), ("Bounce", "mid1", "j", 3))
        self.assertEqual(ev.sub_type, "Permanent/General")
        self.assertEqual(status_for(ev), ("bounced", "bounce:Permanent/General"))
        ev2 = parse_ses_event(H.ses_event("Bounce", "mid1", "b@x.com", bounce_type="Transient"))
        self.assertEqual(status_for(ev2), ("delayed", None))

    def test_other_types(self):
        self.assertEqual(status_for(parse_ses_event(H.ses_event("Delivery", "m", "a@x")))[0], "delivered")
        self.assertEqual(status_for(parse_ses_event(H.ses_event("Complaint", "m", "a@x"))), ("complained", "complaint:abuse"))
        self.assertEqual(status_for(parse_ses_event(H.ses_event("Send", "m", "a@x"))), (None, None))
        self.assertIsNone(parse_ses_event('{"Type":"SubscriptionConfirmation","Message":"x"}'))
        self.assertIsNone(parse_ses_event("not json"))


if __name__ == "__main__":
    unittest.main()


class ConfigTests(unittest.TestCase):
    """Blank .env lines must unset the variable, not set it to ''."""

    def _load(self, text, preset):
        import os
        from bulkmail import config
        tmp = Path(tempfile.mkdtemp())
        (tmp / ".env").write_text(text, encoding="utf-8")
        old_root, old_flag = config.ROOT, config._ENV_LOADED
        old_env = {k: os.environ.get(k) for k in ("AWS_PROFILE", "AWS_ACCESS_KEY_ID",
                                                  "AWS_SECRET_ACCESS_KEY", "AWS_REGION")}
        try:
            config.ROOT, config._ENV_LOADED = tmp, False
            for k, v in preset.items():
                os.environ[k] = v
            config.load_env()
            return config.Settings.from_env(), dict(os.environ)
        finally:
            config.ROOT, config._ENV_LOADED = old_root, old_flag
            for k, v in old_env.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v

    def test_blank_profile_line_unsets_stale_shell_profile(self):
        s, env = self._load("AWS_PROFILE=\nAWS_ACCESS_KEY_ID=AKIA1\nAWS_SECRET_ACCESS_KEY=sec\n"
                            "AWS_REGION=ap-south-1\n", {"AWS_PROFILE": "stale-profile"})
        self.assertNotIn("AWS_PROFILE", env)        # would be ProfileNotFound('') otherwise
        self.assertEqual((s.profile, s.region), ("", "ap-south-1"))

    def test_env_file_overrides_shell(self):
        s, _ = self._load("AWS_REGION=eu-west-1\n", {"AWS_REGION": "us-east-1"})
        self.assertEqual(s.region, "eu-west-1")

    def test_domain_problem(self):
        from bulkmail.config import Settings
        self.assertIn("contains '@'", Settings(from_domain="noreply@mail.example.com").domain_problem())
        self.assertIn("not set", Settings(from_domain="").domain_problem())
        self.assertIn("does not look like", Settings(from_domain="localhost").domain_problem())
        self.assertEqual(Settings(from_domain="mail.example.com").domain_problem(), "")


class IdentityLookupTests(unittest.TestCase):
    """A verified parent domain covers its subdomains."""

    class _FakeSes:
        def __init__(self, known):
            self.known = known
            self.asked = []

        def get_email_identity(self, EmailIdentity):
            self.asked.append(EmailIdentity)
            if EmailIdentity not in self.known:
                raise H.client_error("NotFoundException", "no such identity")
            return self.known[EmailIdentity]

    def test_falls_back_to_parent_domain(self):
        from bulkmail.aws_setup import check_identity
        ses = self._FakeSes({"example.com": {"VerifiedForSendingStatus": True,
                                             "DkimAttributes": {"Status": "SUCCESS"},
                                             "MailFromAttributes": {"MailFromDomain": "mail.example.com",
                                                                    "MailFromDomainStatus": "SUCCESS"}}})
        r = check_identity(ses, "shorts.mail.example.com")
        self.assertEqual((r["exists"], r["identity"], r["inherited"], r["verified"]),
                         (True, "example.com", True, True))
        self.assertEqual(ses.asked, ["shorts.mail.example.com", "mail.example.com", "example.com"])
        self.assertEqual(r["mail_from"], "mail.example.com")

    def test_exact_match_is_not_inherited(self):
        from bulkmail.aws_setup import check_identity
        ses = self._FakeSes({"a.example.com": {"VerifiedForSendingStatus": True,
                                               "DkimAttributes": {"Status": "SUCCESS"}}})
        r = check_identity(ses, "a.example.com")
        self.assertEqual((r["identity"], r["inherited"]), ("a.example.com", False))

    def test_nothing_found(self):
        from bulkmail.aws_setup import check_identity
        r = check_identity(self._FakeSes({}), "a.example.com")
        self.assertEqual((r["exists"], r["tried"]), (False, ["a.example.com", "example.com"]))
