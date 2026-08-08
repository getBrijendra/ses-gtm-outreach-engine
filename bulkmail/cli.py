"""Command-line interface. See README.md for the workflow."""
from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from logging.handlers import RotatingFileHandler
from pathlib import Path

from jinja2 import TemplateError

from . import report as report_mod
from .config import LOGS_DIR, RECIPIENTS_DIR, TEMPLATES_DIR, Settings, boto_session
from .events import EventApplier, poll_queue
from .recipients import is_valid_email, load_recipients
from .sender import FatalSendError, SesSender, build_mime
from .store import JobStore, job_path, list_jobs
from .suppression import Suppression
from .templates import TemplateRenderer, parse_template
from .throttle import DailyBudget, TokenBucket, compute_limits

log = logging.getLogger("bulkmail")


# --------------------------------------------------------------------------- helpers
def setup_logging(verbose: bool):
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fh = RotatingFileHandler(LOGS_DIR / "bulkmail.log", maxBytes=5_000_000, backupCount=5,
                             encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    ch = logging.StreamHandler(sys.stderr)
    ch.setLevel(logging.DEBUG if verbose else logging.WARNING)
    ch.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    root.addHandler(ch)
    for noisy in ("botocore", "boto3", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def resolve_file(arg: str, default_dir: Path) -> Path:
    p = Path(arg)
    if p.is_file():
        return p.resolve()
    alt = default_dir / arg
    if alt.is_file():
        return alt.resolve()
    raise SystemExit(f"file not found: {arg} (also looked in {default_dir})")


def parse_kv(items) -> dict:
    out = {}
    for it in items or []:
        if "=" not in it:
            raise SystemExit(f"--param expects key=value, got '{it}'")
        k, v = it.split("=", 1)
        out[k.strip()] = v
    return out


def die(msg: str, code: int = 2):
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(code)


def render_for(store: JobStore, renderer: TemplateRenderer, rec):
    params = dict(json.loads(store.job()["global_params"] or "{}"))
    params.update(json.loads(rec["params_json"]))
    return renderer.render(params), params


def open_renderer(store: JobStore, warn=True) -> TemplateRenderer:
    job = store.job()
    parsed = parse_template(job["template_path"])
    if warn and parsed.sha != job["template_sha"]:
        print(f"warning: template changed since job was created "
              f"(sha {job['template_sha']} -> {parsed.sha}); rows are re-rendered with the new file")
    return TemplateRenderer(parsed)


# --------------------------------------------------------------------------- commands
def cmd_setup_aws(a):
    from .aws_setup import run_setup
    s = Settings.from_env()
    run_setup(boto_session(), config_set=a.config_set or s.config_set,
              topic_name=a.topic, queue_name=a.queue, from_domain=a.from_domain or s.from_domain)


def cmd_setup_tracking(a):
    from .tracking import remove_tracking, run_setup_tracking
    s = Settings.from_env()
    config_set = a.config_set or s.config_set
    if a.remove:
        remove_tracking(boto_session(), config_set)
        print(f"config set '{config_set}': custom tracking domain removed (back to awstrack.me)")
        return
    domain = (a.domain or "").strip().lower()
    if not domain or "." not in domain or "/" in domain:
        die("--domain must be a host name, e.g. track.example.com")
    base = lambda d: ".".join(d.split(".")[-2:])  # noqa: E731  (good enough for .com/.shop)
    if s.from_domain and base(domain) != base(s.from_domain):
        print(f"warning: {domain} is not under your sending domain {s.from_domain}; "
              "a mismatched link domain looks worse to spam filters")
    from botocore.exceptions import ClientError
    try:
        done = run_setup_tracking(boto_session(), domain=domain, config_set=config_set,
                                  http_only=a.http_only)
    except ClientError as e:
        if "AccessDenied" not in e.response.get("Error", {}).get("Code", ""):
            raise
        die(f"{e.response['Error'].get('Message', e)}\n"
            "attach the 'CustomTrackingDomain' statement from iam-policy.json to this IAM user", 1)
    if not done:
        print("\nnot finished - do the step above and run the same command again")


def cmd_check(a):
    """Read-only: does the current .env actually work? Creates nothing."""
    from botocore.exceptions import ClientError, NoCredentialsError

    from .aws_setup import account_summary, check_identity

    s = Settings.from_env()
    env_file = Path(__file__).resolve().parent.parent / ".env"
    ok = True
    print(f".env:        {env_file}  {'found' if env_file.is_file() else 'MISSING - copy .env.example'}")
    print(f"region:      {s.region or '(unset)'}")
    print(f"credentials: {'explicit keys' if _env_keys() else ('profile ' + s.profile if s.profile else '(none configured)')}")
    print(f"from:        {s.from_addr or '(SES_FROM_DOMAIN unset)'}    reply-to: {s.reply_to or '(unset)'}")
    problem = s.domain_problem()
    if problem:
        ok = False
        print(f"             ! {problem}")

    session = boto_session()
    try:
        ident = session.client("sts").get_caller_identity()
        print(f"identity:    account {ident['Account']}  {ident['Arn']}")
    except (ClientError, NoCredentialsError) as e:
        code = getattr(e, "response", {}).get("Error", {}).get("Code", type(e).__name__)
        print(f"identity:    FAILED ({code}) - credentials are missing, expired or deactivated")
        return die("fix AWS credentials in .env first", 1)

    sesv2 = session.client("sesv2")
    try:
        acct = account_summary(sesv2)
        print(f"SES:         production={acct['production']} sending={acct['sending_enabled']} "
              f"rate={acct['max_send_rate']}/s  24h={acct['sent_24h']:.0f}/{acct['max_24h']:.0f}")
        if not acct["production"]:
            print("             ! SANDBOX: 200/day, 1/s, only verified recipients "
                  "(+ the mailbox simulator). Request production access in the SES console.")
    except ClientError as e:
        ok = False
        print(f"SES:         FAILED ({e.response['Error']['Code']}) - check ses:GetAccount permission/region")

    if s.from_domain:
        try:
            i = check_identity(sesv2, s.from_domain)
            if not i["exists"]:
                ok = False
                print(f"identity:    NO identity in {session.region_name} covers {s.from_domain} "
                      f"(tried {', '.join(i['tried'])}) - verify the domain in SES")
            else:
                ok = ok and bool(i["verified"])
                via = f" (via parent identity '{i['identity']}')" if i["inherited"] else ""
                print(f"identity {s.from_domain}: verified={i['verified']} dkim={i['dkim_status']}{via}")
                if i.get("mail_from"):
                    print(f"             custom MAIL FROM: {i['mail_from']} ({i['mail_from_status']})")
                    if i["mail_from"].lower() == s.from_domain.lower():
                        ok = False
                        print(f"             ! {s.from_domain} is this identity's custom MAIL FROM domain, so its "
                              f"MX points at SES's\n"
                              f"               feedback endpoint. Mail sent to {s.from_addr} is rejected as "
                              f"'address does not exist',\n"
                              f"               so any Reply-All bounces. Send From a domain with real mail "
                              f"hosting (e.g. {i['identity']}).")
                if not i["verified"]:
                    print("             ! add the DKIM CNAME records to DNS and wait for propagation")
        except ClientError as e:
            ok = False
            print(f"identity:    FAILED ({e.response['Error']['Code']})")

    if s.config_set:
        try:
            cs = sesv2.get_configuration_set_event_destinations(ConfigurationSetName=s.config_set)
            dests = [(d["Name"], d.get("Enabled"), len(d.get("MatchingEventTypes", [])))
                     for d in cs.get("EventDestinations", [])]
            print(f"config set '{s.config_set}': event destinations {dests or 'NONE - run setup-aws'}")
            tracked = {t for d in cs.get("EventDestinations", []) if d.get("Enabled")
                       for t in d.get("MatchingEventTypes", [])}
            if dests and not {"OPEN", "CLICK"} <= tracked:
                print("             ! open/click tracking off - run setup-aws to enable it")
            opts = sesv2.get_configuration_set(ConfigurationSetName=s.config_set).get("TrackingOptions") or {}
            print(f"tracking:    {opts.get('CustomRedirectDomain') or 'SES default (awstrack.me)'}"
                  f"{'  https=' + opts['HttpsPolicy'] if opts.get('HttpsPolicy') else ''}")
            if not dests:
                ok = False
        except ClientError as e:
            ok = False
            print(f"config set '{s.config_set}': {e.response['Error']['Code']} - run setup-aws")

    if s.sqs_queue_url:
        try:
            attrs = session.client("sqs").get_queue_attributes(
                QueueUrl=s.sqs_queue_url, AttributeNames=["ApproximateNumberOfMessages"])["Attributes"]
            print(f"SQS queue:   reachable, {attrs.get('ApproximateNumberOfMessages')} message(s) waiting")
        except ClientError as e:
            ok = False
            print(f"SQS queue:   FAILED ({e.response['Error']['Code']})")
    else:
        print("SQS queue:   SQS_EVENTS_QUEUE_URL unset - run setup-aws (no bounce tracking until then)")

    print("\n" + ("ready to send" if ok else "not ready - fix the items above"))
    if not ok:
        raise SystemExit(1)


def _env_keys() -> bool:
    import os
    return bool(os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"))


def cmd_create(a):
    s = Settings.from_env()
    from_domain = a.from_domain or s.from_domain
    if not from_domain:
        die("--from-domain (or SES_FROM_DOMAIN in .env) is required")
    problem = Settings(from_domain=from_domain).domain_problem()
    if problem:
        die(problem)
    from_addr = f"{a.from_local or s.from_local}@{from_domain}"
    reply_to = a.reply_to or s.reply_to
    if reply_to and not is_valid_email(reply_to):
        die(f"bad --reply-to '{reply_to}'")
    if job_path(a.job).exists():
        if not a.force:
            die(f"job '{a.job}' already exists; use --force to recreate (state will be lost)")
        job_path(a.job).unlink()
        for suffix in ("-wal", "-shm"):
            p = Path(str(job_path(a.job)) + suffix)
            if p.exists():
                p.unlink()

    tpl_path = resolve_file(a.template, TEMPLATES_DIR)
    xlsx_path = resolve_file(a.xlsx, RECIPIENTS_DIR)
    parsed = parse_template(tpl_path)
    renderer = TemplateRenderer(parsed)
    global_params = parse_kv(a.param)

    loaded = load_recipients(xlsx_path, a.sheet)
    print(f"sheet '{loaded.sheet}': {len(loaded.recipients)} rows, "
          f"params: {', '.join(loaded.columns) or '(none)'}")

    with Suppression() as sup:
        suppressed = sup.all_emails()

    rows, counts = [], {}
    for rec in loaded.recipients:
        if rec.problem:
            status, err = rec.problem, f"{rec.problem} email '{rec.email}'"
        elif rec.email in suppressed:
            status, err = "suppressed", "on suppression list"
        else:
            try:
                renderer.render({**global_params, **rec.params})
                status, err = "pending", None
            except TemplateError as e:
                status, err = "render_failed", f"{type(e).__name__}: {e}"
        counts[status] = counts.get(status, 0) + 1
        rows.append((rec.row_no, rec.email, rec.params, status, err))

    if counts.get("render_failed") == len(rows) and rows:
        die(f"every row failed to render - first error: {rows[0][4]}")

    with JobStore(a.job, create=True) as store:
        store.create_job(template_path=tpl_path, template_sha=parsed.sha, xlsx_path=xlsx_path,
                         sheet=loaded.sheet, from_addr=from_addr, from_name=a.from_name or s.from_name,
                         reply_to=reply_to, config_set=a.config_set or s.config_set,
                         global_params=global_params)
        store.add_recipients(rows)
        print(f"job '{a.job}' created at {store.path}")
        for k in ("pending", "invalid", "duplicate", "empty", "suppressed", "render_failed"):
            if counts.get(k):
                print(f"  {k:<14}{counts[k]:>8}")
    if counts.get("render_failed"):
        print("render_failed rows: fix the template/columns and recreate with --force, "
              "or leave them - they will not be sent")


def cmd_preview(a):
    with JobStore(a.job) as store:
        rec = store.get_recipient(row_no=a.row) if a.row else store.get_recipient()
        if rec is None:
            die("no such row in job")
        rendered, params = render_for(store, open_renderer(store), rec)
    out = Path(a.out) if a.out else TEMPLATES_DIR / f"{a.job}.preview.html"
    out.write_text(rendered.html, encoding="utf-8")
    print(f"row {rec['row_no']}  to: {rec['email']}")
    print(f"subject: {rendered.subject}")
    print(f"html -> {out}")
    print("--- text part ---")
    print(rendered.text)


def _ses_client():
    return boto_session().client("sesv2")


def cmd_send_test(a):
    if not is_valid_email(a.to):
        die(f"bad --to '{a.to}'")
    with JobStore(a.job) as store:
        job = store.job()
        rec = store.get_recipient(row_no=a.row) if a.row else store.get_recipient()
        if rec is None:
            die("no such row in job")
        rendered, _ = render_for(store, open_renderer(store), rec)
        msg = build_mime(from_addr=job["from_addr"], from_name=job["from_name"] or "", to_addr=a.to,
                         reply_to=job["reply_to"] or "", subject=f"[TEST] {rendered.subject}",
                         html=rendered.html, text=rendered.text,
                         unsubscribe_mailto=job["reply_to"] or None)
        sender = SesSender(_ses_client(), config_set=job["config_set"], job_name=job["name"])
        res = sender.send(msg, f"test-{rec['id']}")
    if res.ok:
        print(f"sent test (row {rec['row_no']} rendered) to {a.to}: MessageId {res.message_id}")
    else:
        die(f"send failed: {res.error}", 1)


def cmd_send(a):
    s = Settings.from_env()
    store = JobStore(a.job)
    job = store.job()
    if job["status"] == "completed" and not a.retry_inflight:
        print("job already completed"); return
    renderer = open_renderer(store)

    inflight = store.count_where(("sending",))
    if inflight and not a.retry_inflight:
        print(f"warning: {inflight} rows are stuck in 'sending' from an interrupted run; "
              f"they may or may not have gone out. Re-run with --retry-inflight to resend them.")
    pending = store.count_where(("pending",)) + (inflight if a.retry_inflight else 0)
    if not pending:
        print("nothing to send"); store.set_job_status("completed"); store.close(); return

    if a.dry_run:
        n_ok = n_bad = 0
        for rec in store.iter_sendable(a.retry_inflight, a.limit):
            try:
                render_for(store, renderer, rec); n_ok += 1
            except TemplateError as e:
                n_bad += 1; print(f"  row {rec['row_no']} {rec['email']}: {e}")
        print(f"dry-run: {n_ok} rows render fine, {n_bad} would fail; no email sent"); store.close(); return

    ses = _ses_client()
    quota = ses.get_account().get("SendQuota", {})
    rate, budget_n = compute_limits(quota, rate_override=a.rate, daily_cap=a.daily_cap,
                                    rate_factor=s.send_rate_factor)
    print(f"SES quota: {quota.get('MaxSendRate')}/s, {quota.get('SentLast24Hours', 0):.0f}/"
          f"{quota.get('Max24HourSend')} last 24h  ->  using {rate:.2f}/s, budget {budget_n} this run")
    if budget_n <= 0:
        store.set_job_status("quota_exhausted", "24h quota exhausted at start")
        print("24h quota exhausted - try again later (SES quota is a rolling 24h window)")
        store.close(); return

    bucket = TokenBucket(rate)
    budget = DailyBudget(budget_n)
    workers = a.workers or s.max_workers
    sender = SesSender(ses, config_set=job["config_set"], job_name=job["name"])
    stop = threading.Event()
    fatal: list[str] = []
    stats = {"sent": 0, "failed": 0, "render_failed": 0}
    t0 = time.monotonic()

    def worker(rec):
        if stop.is_set():
            return rec["id"], None, "stopped"
        try:
            rendered, _ = render_for(store, renderer, rec)
        except TemplateError as e:
            return rec["id"], None, f"render:{type(e).__name__}: {e}"
        msg = build_mime(from_addr=job["from_addr"], from_name=job["from_name"] or "",
                         to_addr=rec["email"], reply_to=job["reply_to"] or "",
                         subject=rendered.subject, html=rendered.html, text=rendered.text,
                         unsubscribe_mailto=job["reply_to"] or None)
        try:
            res = sender.send(msg, rec["id"])
        except FatalSendError as e:
            fatal.append(str(e)); stop.set()
            return rec["id"], None, f"fatal:{e}"
        return rec["id"], res, None

    def finish(fut):
        rid, res, err = fut.result()
        if err == "stopped" or (err and err.startswith("fatal:")):
            # not attempted: put it back so the next run picks it up
            store.mark_failed(rid, err.removeprefix("fatal:"), status="pending")
            budget.give_back()
            return
        if err and err.startswith("render:"):
            store.mark_failed(rid, err[7:], status="render_failed"); stats["render_failed"] += 1
            budget.give_back()
            return
        if res.ok:
            store.mark_sent(rid, res.message_id); stats["sent"] += 1
        else:
            store.mark_failed(rid, res.error); stats["failed"] += 1

    def progress(final=False):
        done = stats["sent"] + stats["failed"] + stats["render_failed"]
        el = time.monotonic() - t0
        rem = pending - done
        eta = f"{rem / (done / el):.0f}s" if done and el else "?"
        print(f"\r{'done' if final else '    '} sent={stats['sent']} failed={stats['failed']} "
              f"render_failed={stats['render_failed']} remaining={rem} "
              f"elapsed={el:.0f}s eta={eta}   ", end="\n" if final else "", flush=True)

    store.set_job_status("running")
    outcome = "completed"
    futures = set()
    submitted = 0
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for rec in store.iter_sendable(a.retry_inflight, a.limit):
                if stop.is_set():
                    break
                if not budget.take():
                    outcome = "quota_exhausted"; break
                bucket.acquire()
                store.mark_sending(rec["id"])
                futures.add(pool.submit(worker, rec))
                submitted += 1
                if len(futures) >= workers * 2:
                    done, futures = wait(futures, return_when=FIRST_COMPLETED)
                    for f in done:
                        finish(f)
                if submitted % 25 == 0:
                    progress()
            for f in futures:                    # drain
                finish(f)
            futures = set()
    except KeyboardInterrupt:
        print("\ninterrupted - waiting for in-flight sends...")
        stop.set()
        for f in futures:
            try:
                finish(f)
            except Exception:
                log.exception("finish after interrupt")
        outcome = "paused"
    progress(final=True)

    if fatal:
        outcome = "aborted"
        store.set_job_status("aborted", fatal[0])
        print(f"ABORTED: {fatal[0]}")
    elif outcome == "quota_exhausted":
        store.set_job_status("quota_exhausted", "24h budget used")
        print("stopped: 24h send budget used; run `send` again later to continue")
    elif outcome == "paused":
        store.set_job_status("paused")
        print("paused; run `send` again to resume")
    else:
        left = store.count_where(("pending",))
        if left:
            store.set_job_status("paused")
            print(f"{left} rows still pending (--limit?); run `send` again to continue")
        else:
            store.set_job_status("completed")
    store.close()
    if fatal:
        raise SystemExit(1)


def cmd_poll_events(a):
    s = Settings.from_env()
    queue_url = a.queue_url or s.sqs_queue_url
    if not queue_url:
        die("SQS_EVENTS_QUEUE_URL not set (run setup-aws first)")
    if a.job and not job_path(a.job).exists():
        die(f"job '{a.job}' not found")
    sqs = boto_session().client("sqs")
    applier = EventApplier(job_filter=a.job)
    try:
        n = poll_queue(sqs, queue_url, applier, follow=a.follow, max_empty=a.max_empty)
    except KeyboardInterrupt:
        n = -1
    finally:
        print(f"events: {applier.stats}")
        applier.close()
    if n == 0:
        print("queue empty")


def cmd_status(a):
    if not a.job:
        jobs = list_jobs()
        if not jobs:
            print("no jobs yet"); return
        for name in jobs:
            with JobStore(name) as st:
                j = st.job(); c = st.counts(); e = st.engagement_counts()
                print(f"{name:<24} {j['status']:<16} total={sum(c.values()):<6} "
                      f"pending={c.get('pending', 0):<6} sent={sum(v for k, v in c.items() if k in ('sent', 'delivered', 'bounced', 'complained', 'delayed')):<6} "
                      f"delivered={c.get('delivered', 0):<6} bounced={c.get('bounced', 0):<5} "
                      f"complained={c.get('complained', 0):<4} failed={c.get('failed', 0):<4} "
                      f"opened={e['opened']:<5} clicked={e['clicked']}")
        return
    with JobStore(a.job) as store:
        print("\n".join(report_mod.summary_lines(store)))
        if a.errors:
            for r in store.all_recipients():
                if r["error"] and r["status"] not in ("delivered", "sent"):
                    print(f"  row {r['row_no']:<6} {r['status']:<14} {r['email']:<40} {r['error']}")


def cmd_report(a):
    with JobStore(a.job) as store:
        out = a.out or (store.path.with_suffix(".xlsx"))
        p = report_mod.export(store, out)
        print("\n".join(report_mod.summary_lines(store)))
        print(f"report -> {p}")


def cmd_suppress(a):
    with Suppression() as sup:
        if a.action == "list":
            rows = sup.rows()
            for r in rows:
                print(f"{r['email']:<45} {r['reason']:<28} {r['source_job'] or '-':<16} {r['ts']}")
            print(f"{len(rows)} address(es)")
        elif a.action == "add":
            if not is_valid_email(a.email):
                die(f"bad email '{a.email}'")
            print("added" if sup.add(a.email, a.reason or "manual", "manual") else "already listed")
        elif a.action == "remove":
            print("removed" if sup.remove(a.email) else "not listed")


def cmd_reset(a):
    with JobStore(a.job) as store:
        n = store.reset_status(a.from_status, "pending")
        if store.job()["status"] in ("completed", "aborted", "quota_exhausted"):
            store.set_job_status("paused")
        print(f"{n} rows moved {a.from_status} -> pending")


# --------------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bulkmail.py",
                                description="Bulk email over AWS SES from an Excel sheet.")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    x = sub.add_parser("check", help="read-only: verify credentials, SES identity, config set, queue")
    x.set_defaults(fn=cmd_check)

    x = sub.add_parser("setup-aws", help="create SNS topic, SQS queue and SES configuration set")
    x.add_argument("--config-set", help="default SES_CONFIG_SET from .env")
    x.add_argument("--topic", default="bulkmail-events")
    x.add_argument("--queue", default="bulkmail-events")
    x.add_argument("--from-domain")
    x.set_defaults(fn=cmd_setup_aws)

    x = sub.add_parser("setup-tracking",
                       help="custom open/click tracking domain (ACM + CloudFront + SES); re-run until done")
    x.add_argument("--domain", help="e.g. track.example.com")
    x.add_argument("--config-set", help="default SES_CONFIG_SET from .env")
    x.add_argument("--http-only", action="store_true",
                   help="plain http: one CNAME to r.<region>.awstrack.me, no certificate")
    x.add_argument("--remove", action="store_true", help="go back to SES's default tracking domain")
    x.set_defaults(fn=cmd_setup_tracking)

    x = sub.add_parser("create", help="build a job from an xlsx + template")
    x.add_argument("--job", required=True)
    x.add_argument("--xlsx", required=True, help="path or name under recipients/")
    x.add_argument("--template", required=True, help="path or name under templates/")
    x.add_argument("--sheet")
    x.add_argument("--from-domain"); x.add_argument("--from-local"); x.add_argument("--from-name")
    x.add_argument("--reply-to"); x.add_argument("--config-set")
    x.add_argument("--param", action="append", metavar="KEY=VALUE",
                   help="global template param (repeatable); row columns override it")
    x.add_argument("--force", action="store_true", help="recreate an existing job")
    x.set_defaults(fn=cmd_create)

    x = sub.add_parser("preview", help="render one row to an html file")
    x.add_argument("--job", required=True); x.add_argument("--row", type=int, help="Excel row number")
    x.add_argument("--out")
    x.set_defaults(fn=cmd_preview)

    x = sub.add_parser("send-test", help="send one rendered row to your own address")
    x.add_argument("--job", required=True); x.add_argument("--to", required=True)
    x.add_argument("--row", type=int)
    x.set_defaults(fn=cmd_send_test)

    x = sub.add_parser("send", help="send / resume the job")
    x.add_argument("--job", required=True)
    x.add_argument("--rate", type=float, help="max sends per second (capped by SES)")
    x.add_argument("--daily-cap", type=int, help="max sends this run")
    x.add_argument("--workers", type=int)
    x.add_argument("--limit", type=int, help="only process the first N sendable rows")
    x.add_argument("--retry-inflight", action="store_true",
                   help="also resend rows left in 'sending' by a crashed run")
    x.add_argument("--dry-run", action="store_true", help="render only, no SES calls")
    x.set_defaults(fn=cmd_send)

    x = sub.add_parser("poll-events", help="drain SQS: delivery / bounce / complaint / open / click events")
    x.add_argument("--job", help="restrict to one job (default: all jobs)")
    x.add_argument("--queue-url")
    x.add_argument("--follow", action="store_true", help="keep polling until Ctrl+C")
    x.add_argument("--max-empty", type=int, default=2, help="stop after N empty long-polls")
    x.set_defaults(fn=cmd_poll_events)

    x = sub.add_parser("status", help="counts per status (all jobs if --job omitted)")
    x.add_argument("--job"); x.add_argument("--errors", action="store_true", help="list failed rows")
    x.set_defaults(fn=cmd_status)

    x = sub.add_parser("report", help="export summary + per-recipient xlsx/csv")
    x.add_argument("--job", required=True); x.add_argument("--out", help=".xlsx or .csv")
    x.set_defaults(fn=cmd_report)

    x = sub.add_parser("suppress", help="manage the global suppression list")
    x.add_argument("action", choices=["list", "add", "remove"])
    x.add_argument("email", nargs="?"); x.add_argument("--reason")
    x.set_defaults(fn=cmd_suppress)

    x = sub.add_parser("reset", help="move rows of a status back to pending (e.g. failed)")
    x.add_argument("--job", required=True)
    x.add_argument("--from-status", default="failed", choices=["failed", "sending", "render_failed"])
    x.set_defaults(fn=cmd_reset)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose)
    if args.cmd == "suppress" and args.action in ("add", "remove") and not args.email:
        die("email required")
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        args.fn(args)
    except FileNotFoundError as e:
        die(str(e))
    except (ValueError, TemplateError) as e:
        die(str(e))
    except ClientError as e:
        err = e.response.get("Error", {})
        log.exception("AWS call failed")
        die(f"AWS {err.get('Code', 'error')}: {err.get('Message', e)}", 1)
    except BotoCoreError as e:
        # ProfileNotFound, NoCredentials, endpoint/connection problems, ...
        log.exception("AWS setup problem")
        die(f"{type(e).__name__}: {e}", 1)
