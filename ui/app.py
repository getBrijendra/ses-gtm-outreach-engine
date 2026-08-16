"""Bulk Mail dashboard: campaign results + a command builder for bulkmail.py.

Run:  ui.bat   (or: python -m streamlit run ui/app.py)
Reads the job databases directly; every action goes through the normal CLI
(bulkmail.py) in a subprocess, so the UI never sends mail by itself.
"""
from __future__ import annotations

import base64
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
import data  # noqa: E402

from bulkmail import config  # noqa: E402
from bulkmail.config import Settings  # noqa: E402

st.set_page_config(page_title="Bulk Mail", page_icon="✉️", layout="wide")

STATUS_HELP = {
    "delivered": "accepted by the recipient's mail server (may still be filtered to spam)",
    "bounced": "hard bounce - address added to the suppression list",
    "delayed": "soft bounce / delay - SES gave up or is still retrying",
    "complained": "recipient pressed 'Report spam' (only some providers report this)",
}


# --------------------------------------------------------------------------- data (cached)
@st.cache_data(ttl=20, show_spinner=False)
def overview_df() -> pd.DataFrame:
    return data.overview()


@st.cache_data(ttl=20, show_spinner=False)
def job_data(name: str) -> dict:
    return data.load_job(name)


@st.cache_data(ttl=20, show_spinner=False)
def suppression_df() -> pd.DataFrame:
    return data.suppression()


def refresh():
    st.cache_data.clear()


# --------------------------------------------------------------------------- command runner
def cmd_text(args: list[str]) -> str:
    return subprocess.list2cmdline(["python", "bulkmail.py", *args])


def run_cli(args: list[str], label: str | None = None) -> int:
    """Run bulkmail.py with live output in the page. Returns the exit code."""
    st.caption(f"$ {cmd_text(args)}")
    box = st.empty()
    lines: list[str] = []
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    with st.spinner(label or "running..."):
        proc = subprocess.Popen([sys.executable, "bulkmail.py", *args], cwd=data.ROOT,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", env=env)
        for line in proc.stdout:
            lines.append(line.rstrip("\n"))
            box.code("\n".join(lines[-400:]) or " ", language="text")
        code = proc.wait()
    (st.success if code == 0 else st.error)(f"exit code {code}")
    refresh()
    return code


# --------------------------------------------------------------------------- pages
def page_overview():
    st.title("Campaigns")
    c1, c2 = st.columns([1, 5])
    pull = c1.button("Pull events from SQS", type="primary",
                     help="python bulkmail.py poll-events - delivery, bounce, complaint, open, click")
    if c2.button("Reload"):
        refresh()
    if pull:
        run_cli(["poll-events"], "draining the SES event queue...")

    df = overview_df()
    if df.empty:
        st.info("No jobs yet - create one under **Run commands**.")
        return
    st.dataframe(
        df, hide_index=True,
        column_config={
            "delivered %": st.column_config.NumberColumn(format="%.1f%%"),
            "open %": st.column_config.NumberColumn(format="%.1f%%"),
            "click %": st.column_config.NumberColumn(format="%.1f%%"),
        },
    )
    st.caption("Open / click columns are empty for campaigns sent before tracking was enabled. "
               "Rates are per delivered mail. Events only appear after **Pull events from SQS**.")


def _metric_row(m: dict):
    cols = st.columns(7)
    cols[0].metric("Sent", f"{m['sent']:,}", help=f"{m['pending']:,} still pending" if m["pending"] else None)
    cols[1].metric("Delivered", f"{m['delivered']:,}", f"{m['delivered_pct']:.1f}%", delta_color="off",
                   help=STATUS_HELP["delivered"])
    cols[2].metric("Hard bounced", f"{m['hard_bounced']:,}", f"{m['hard_bounced_pct']:.1f}%",
                   delta_color="off", help=STATUS_HELP["bounced"])
    cols[3].metric("Soft bounced", f"{m['soft_bounced']:,}", help=STATUS_HELP["delayed"])
    cols[4].metric("Spam complaints", f"{m['complained']:,}", f"{m['complained_pct']:.2f}%",
                   delta_color="off", help=STATUS_HELP["complained"])
    if m["tracked"]:
        cols[5].metric("Opened", f"{m['opened']:,}", f"{m['opened_pct']:.1f}%", delta_color="off",
                       help="unique recipients, excluding security-scanner prefetches")
        cols[6].metric("Clicked", f"{m['clicked']:,}", f"{m['clicked_pct']:.1f}%", delta_color="off",
                       help="unique recipients, excluding security-scanner prefetches")
    else:
        cols[5].metric("Opened", "-", help="no open events: sent before tracking was enabled, or not polled yet")
        cols[6].metric("Clicked", "-")


def page_campaign():
    names = data.jobs()
    if not names:
        st.info("No jobs yet.")
        return
    newest = data.newest_job()
    default = st.session_state.get("job") if st.session_state.get("job") in names else newest
    c1, c2 = st.columns([3, 1])
    name = c1.selectbox("Campaign", names, index=names.index(default), key="job")
    if c2.button("Pull events", help="poll-events, then reload"):
        run_cli(["poll-events"], "draining the SES event queue...")
    d = job_data(name)
    job, rdf, edf = d["job"], d["recipients"], d["events"]
    m = data.metrics(d)

    st.title(name)
    st.caption(f"{job['status']} · created {job['created_at'][:16]} · from {job['from_name'] or ''} "
               f"<{job['from_addr']}> · reply-to {job['reply_to'] or '-'} · "
               f"template {Path(job['template_path']).name}")
    _metric_row(m)
    if m["scanned"]:
        st.caption(f"{m['scanned']:,} recipients' mail servers fetched the pixel/links within "
                   f"{data.SCANNER_WINDOW_S}s of sending or with a scanner user agent - security scanners "
                   "(Microsoft Defender, Mimecast, ...), not people. They are excluded from Opened / Clicked.")
    if m["complained_pct"] > 0.1:
        st.warning("Complaint rate is above 0.1% - SES reviews accounts at 0.1% and may pause sending at 0.5%.")
    if m["hard_bounced_pct"] > 5:
        st.warning("Hard-bounce rate is above 5% - SES reviews accounts at 5% and may pause sending at 10%. "
                   "Clean the list before the next send.")

    t_rec, t_bounce, t_eng, t_ev, t_prev = st.tabs(["Recipients", "Bounces", "Engagement", "Event log", "Preview"])

    with t_rec:
        f1, f2, f3 = st.columns([2, 1, 2])
        statuses = sorted(rdf["status"].unique())
        pick = f1.multiselect("Status", statuses, placeholder="all")
        eng = f2.selectbox("Engagement", ["any", "opened", "clicked", "not opened"])
        q = f3.text_input("Search email / name / company")
        view = rdf
        if pick:
            view = view[view["status"].isin(pick)]
        if eng == "opened":
            view = view[view["opens"] > 0]
        elif eng == "clicked":
            view = view[view["clicks"] > 0]
        elif eng == "not opened":
            view = view[view["opens"] == 0]
        if q:
            hay = view[["email", "first_name", "last_name", "company_name"]].astype(str).agg(" ".join, axis=1)
            view = view[hay.str.contains(q, case=False, regex=False)]
        cols = ["row_no", "email", "first_name", "last_name", "title", "company_name", "status",
                "opens", "clicks", "scanner_opens", "scanner_clicks", "bounce_reason", "error", "sent_at"]
        st.dataframe(view[cols], hide_index=True, height=520)
        st.download_button(f"Download {len(view):,} rows as CSV", view[cols].to_csv(index=False),
                           file_name=f"{name}-recipients.csv", mime="text/csv")

    with t_bounce:
        b = rdf[rdf["bounce_reason"] != ""]
        if b.empty:
            st.info("No bounces recorded.")
        else:
            counts = b["bounce_reason"].value_counts().rename_axis("reason").reset_index(name="recipients")
            st.bar_chart(counts, x="reason", y="recipients", horizontal=True)
            if (counts["reason"] == "DMARC policy failure").any():
                st.error("Receivers rejected mail with a DMARC error. A DMARC permerror usually means the "
                         "domain publishes more than one `_dmarc` TXT record - keep exactly one.")
            if (counts["reason"] == "On SES suppression list").any():
                st.warning("Some addresses were on the SES account suppression list: they had already bounced. "
                           "Run **Pull events** before creating a job so the local list filters them out.")
            bev = edf[edf["event"] == "Bounce"]
            detail = (bev.assign(reason=[data.classify_bounce(s, g) for s, g in zip(bev["detail"], bev["diagnostic"])])
                      .groupby(["reason", "detail", "diagnostic"], dropna=False).size()
                      .reset_index(name="events").sort_values("events", ascending=False))
            st.dataframe(detail, hide_index=True)

    with t_eng:
        if not m["tracked"]:
            st.info("No open / click events for this campaign. Tracking applies to mail sent after "
                    "`setup-aws` enabled OPEN and CLICK on the configuration set; pull events to load new ones.")
        else:
            _engagement(rdf, edf)

    with t_ev:
        emails = rdf.loc[rdf["message_id"].notna(), "email"].tolist()
        who = st.selectbox("Recipient", ["(all events)"] + emails)
        ev = edf if who == "(all events)" else edf[edf["email"] == who]
        st.dataframe(ev[["time", "email", "event", "scanner", "after_send_s", "detail", "diagnostic",
                         "user_agent", "ip"]].sort_values("time", ascending=False),
                     hide_index=True, height=480)

    with t_prev:
        _preview(name, rdf)


def _engagement(rdf: pd.DataFrame, edf: pd.DataFrame):
    show_bots = st.toggle("Include security-scanner hits", value=False)
    e = edf[edf["event"].isin(["Open", "Click"])].dropna(subset=["time"])
    if not show_bots:
        e = e[~e["scanner"]]
    if e.empty:
        st.info("No human opens or clicks yet - every hit so far came from a security scanner.")
        return
    per_hour = (e.set_index("time").groupby("event").resample("1h").size()
                .unstack(0, fill_value=0))
    st.subheader("Opens and clicks per hour (UTC)")
    st.line_chart(per_hour)
    c1, c2 = st.columns(2)
    links = (e[e["event"] == "Click"].groupby("detail")
             .agg(clicks=("email", "size"), people=("email", "nunique"))
             .sort_values("clicks", ascending=False).reset_index().rename(columns={"detail": "link"}))
    c1.subheader("Clicked links")
    c1.dataframe(links, hide_index=True)
    top = rdf[rdf["opens"] > 0].sort_values(["clicks", "opens"], ascending=False)
    c2.subheader("Most engaged")
    c2.dataframe(top[["email", "first_name", "company_name", "opens", "clicks"]].head(100), hide_index=True)


def _preview(name: str, rdf: pd.DataFrame):
    from bulkmail.cli import open_renderer, render_for
    from bulkmail.store import JobStore

    row_no = st.selectbox("Excel row", rdf["row_no"].tolist(),
                          format_func=lambda r: f"{r} - {rdf.loc[rdf['row_no'] == r, 'email'].iloc[0]}")
    try:
        with JobStore(name) as store:
            rec = store.get_recipient(row_no=int(row_no))
            rendered, _ = render_for(store, open_renderer(store, warn=False), rec)
    except Exception as e:
        st.error(f"cannot render: {e}")
        return
    st.markdown(f"**Subject:** {rendered.subject}")
    # data: URL -> opaque origin: spreadsheet values are rendered unescaped, so keep
    # any script in them away from the dashboard's own origin
    b64 = base64.b64encode(rendered.html.encode("utf-8")).decode("ascii")
    st.iframe(f"data:text/html;charset=utf-8;base64,{b64}", height=760)


def page_suppression():
    st.title("Suppression list")
    st.caption("Addresses that hard-bounced or complained. `create` skips them; they are never mailed again.")
    df = suppression_df()
    if df.empty:
        st.info("Empty.")
    else:
        q = st.text_input("Search")
        view = df[df["email"].str.contains(q, case=False, regex=False)] if q else df
        st.dataframe(view, hide_index=True, height=480)
        st.caption(f"{len(view):,} of {len(df):,} addresses")
    with st.expander("Add or remove an address"):
        email = st.text_input("Email")
        reason = st.text_input("Reason (for add)", "manual")
        c1, c2 = st.columns(2)
        if c1.button("Add", disabled=not email):
            run_cli(["suppress", "add", email, "--reason", reason])
        if c2.button("Remove", disabled=not email):
            run_cli(["suppress", "remove", email])


# --------------------------------------------------------------------------- command builder
def page_commands():
    st.title("Run commands")
    st.caption("Builds a `bulkmail.py` command you can copy into a terminal (run it from the repo root), "
               "or run here with live output.")
    s = Settings.from_env()
    names = data.jobs()
    action = st.radio("Step", ["1. Check setup", "2. Create campaign", "3. Preview / test send",
                               "4. Send", "5. Pull events", "Report / reset"], horizontal=True, key="step")
    args: list[list[str]] = []          # one or more commands, run in order
    danger = None

    if action.startswith("1"):
        what = st.radio("Command", ["check (read-only)", "setup-aws (create / update SNS, SQS, config set)",
                                    "setup-tracking (custom open/click domain; re-run until done)"])
        if what.startswith("check"):
            args = [["check"]]
        elif what.startswith("setup-aws"):
            args = [["setup-aws"]]
        else:
            domain = st.text_input("Tracking domain", "track.example.com")
            args = [["setup-tracking", "--domain", domain]]

    elif action.startswith("2"):
        c1, c2 = st.columns(2)
        job = c1.text_input("Job name", placeholder="e.g. av-follow-up")
        tpls = data.list_files(config.TEMPLATES_DIR, ("*.html",))
        template = c2.selectbox("Template (templates/)", tpls)
        xlsxs = data.list_files(config.RECIPIENTS_DIR, ("*.xlsx",))
        xlsx = c1.selectbox("Recipients (recipients/)", xlsxs)
        sheet = c2.text_input("Sheet (blank = first)")
        # sender defaults: the newest campaign's, else .env
        last = job_data(data.newest_job())["job"] if names else {}
        from_local = c1.text_input("From local part", (last.get("from_addr") or "").split("@")[0] or s.from_local)
        from_name = c2.text_input("From name", last.get("from_name") or s.from_name)
        reply_to = c1.text_input("Reply-to", last.get("reply_to") or s.reply_to)
        params = c2.text_area("Global params, one key=value per line", height=80)
        force = st.checkbox("--force: recreate an existing job (its state and history are lost)")
        pull_first = st.checkbox("Pull events first, so recent bounces are suppressed", value=True)
        cmd = ["create", "--job", job, "--xlsx", xlsx, "--template", template]
        for flag, val in (("--sheet", sheet), ("--from-local", from_local), ("--from-name", from_name),
                          ("--reply-to", reply_to)):
            if val.strip():
                cmd += [flag, val.strip()]
        for line in params.splitlines():
            if line.strip():
                cmd += ["--param", line.strip()]
        if force:
            cmd.append("--force")
            danger = f"--force deletes job '{job}' and its delivery history before recreating it."
        args = ([["poll-events"]] if pull_first else []) + ([cmd] if job else [])
        if not job:
            st.info("Enter a job name.")
        elif job in names and not force:
            st.warning(f"Job '{job}' exists - `create` will refuse without --force.")

    elif action.startswith("3"):
        if not names:
            st.info("Create a job first."); return
        job = st.selectbox("Job", names, index=names.index(data.newest_job()))
        row = st.number_input("Excel row (0 = first)", min_value=0, step=1)
        which = st.radio("Command", ["preview (write html)", "send-test (one mail to you)"])
        if which.startswith("preview"):
            cmd = ["preview", "--job", job]
        else:
            to = st.text_input("Send test to", s.reply_to)
            cmd = ["send-test", "--job", job, "--to", to]
        if row:
            cmd += ["--row", str(int(row))]
        args = [cmd]

    elif action.startswith("4"):
        if not names:
            st.info("Create a job first."); return
        job = st.selectbox("Job", names, index=names.index(data.newest_job()))
        m = data.metrics(job_data(job))
        st.caption(f"{m['pending']:,} pending of {m['total']:,} recipients")
        c1, c2, c3 = st.columns(3)
        limit = c1.number_input("--limit (0 = all)", min_value=0, step=50)
        cap = c2.number_input("--daily-cap (0 = none)", min_value=0, step=100)
        rate = c3.number_input("--rate per second (0 = SES max x factor)", min_value=0.0, step=1.0)
        dry = st.checkbox("--dry-run (render only, no email)")
        inflight = st.checkbox("--retry-inflight (resend rows a crash left in 'sending')")
        cmd = ["send", "--job", job]
        for flag, val in (("--limit", limit), ("--daily-cap", cap)):
            if val:
                cmd += [flag, str(int(val))]
        if rate:
            cmd += ["--rate", f"{rate:g}"]
        if dry:
            cmd.append("--dry-run")
        if inflight:
            cmd.append("--retry-inflight")
        args = [cmd]
        if not dry:
            n = min(m["pending"], int(limit) or m["pending"], int(cap) or m["pending"])
            if n == 0 and not inflight:
                st.info("Nothing pending - every row was already sent. Use **Report / reset** to retry failed rows.")
                return
            danger = f"This sends real email to up to {n:,} recipients."
        st.caption("Afterwards: **5. Pull events** (a few minutes later) to record deliveries, bounces and opens.")

    elif action.startswith("5"):
        job = st.selectbox("Restrict to job", ["(all jobs)"] + names)
        follow = st.checkbox("--follow (keep polling until stopped; better in a terminal)")
        cmd = ["poll-events"]
        if job != "(all jobs)":
            cmd += ["--job", job]
        if follow:
            cmd.append("--follow")
        args = [cmd]

    else:
        if not names:
            st.info("No jobs."); return
        job = st.selectbox("Job", names, index=names.index(data.newest_job()))
        which = st.radio("Command", ["status --errors", "report (xlsx)", "reset failed -> pending",
                                     "reset sending -> pending"])
        if which.startswith("status"):
            args = [["status", "--job", job, "--errors"]]
        elif which.startswith("report"):
            args = [["report", "--job", job]]
        else:
            args = [["reset", "--job", job, "--from-status", which.split()[1]]]

    if not args:
        return
    st.subheader("Command")
    st.code("\n".join(cmd_text(a) for a in args), language="bash")
    ok = True
    if danger:
        st.warning(danger)
        ok = st.checkbox("I understand - run it", key=f"confirm-{action}")
    if st.button("Run", type="primary", disabled=not ok):
        for a in args:
            if run_cli(a) != 0:
                break


# --------------------------------------------------------------------------- nav
PAGES = {"Campaigns": page_overview, "Campaign detail": page_campaign,
         "Suppression": page_suppression, "Run commands": page_commands}
with st.sidebar:
    st.header("✉️ Bulk Mail")
    page = st.radio("Page", list(PAGES), label_visibility="collapsed", key="page")
    st.divider()
    st.caption(f"jobs: `{config.JOBS_DIR}`")
PAGES[page]()
