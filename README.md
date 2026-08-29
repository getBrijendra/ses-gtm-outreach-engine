# SES GTM Outreach Engine

Go-to-market (GTM) engineering project: an outbound email engine that takes a prospect
list from Excel, personalises a multi-step campaign, sends it through **Amazon SES**,
and feeds delivery, bounce, complaint, open and click events back into per-campaign reporting.

It automates the repetitive parts of outbound while keeping the sending domain healthy:
quota-aware sending, resumable jobs, and a suppression list applied to every new campaign.

## GTM workflow

```mermaid
flowchart LR
    A[Prospect list<br/>Excel] --> B[Validate, dedupe,<br/>check suppression]
    T[Campaign templates<br/>Jinja2 + HTML] --> B
    B --> C[(Job database<br/>SQLite)]
    C --> D[Rate-limited sender]
    D --> E[Amazon SES]
    E --> F[SNS] --> G[SQS]
    G --> H[Event poller]
    H --> C
    H --> S[(Suppression list)]
    S --> B
    C --> R[Dashboard and<br/>Excel reports]
```

| GTM need | How it is handled |
|---|---|
| Personalisation at scale | Every spreadsheet column is a template variable; missing data is caught before sending |
| Multi-step campaigns | Example sequence in `templates/ai-voice-agent/` (opener, second angle, follow-up) |
| Deliverability | Live SES quota and rate limits, staged rollout with `--limit`, bounce and complaint suppression |
| Reliability | One SQLite file per job, so a run can be paused, resumed and audited |
| Measurement | Delivery, bounce reasons, opens and clicks in a Streamlit dashboard or Excel report |
| Brand trust | Optional custom HTTPS tracking domain (ACM + CloudFront) |

**Stack:** Python, Amazon SES, SNS, SQS, ACM, CloudFront, IAM, SQLite, Jinja2, Streamlit

Use it only for recipients you are allowed to contact, include a working unsubscribe
route, and follow the email laws that apply to you.

## Project layout

```
bulkmail.py        CLI entry point
setup_aws.py       shortcut for `bulkmail.py setup-aws`
iam-policy.json    IAM policy to attach to the sending user
bulkmail/          the package (config, recipients, templates, store, sender, events, ...)
ui/                Streamlit dashboard
templates/         email templates (sample + example campaign)
recipients/        Excel lists (sample.xlsx uses SES mailbox-simulator addresses)
jobs/              one SQLite file per job + suppression.sqlite3   (gitignored)
logs/              rotating log                                    (gitignored)
tests/             unit + flow tests with fake SES/SQS, no AWS calls
```

## 1. Install

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env   # then edit
```

`.env` keys:

| key | meaning |
|---|---|
| `AWS_REGION` | SES region (must be where your domain identity lives) |
| `AWS_PROFILE` **or** `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` | credentials |
| `SES_FROM_DOMAIN` | verified sending (sub)domain, e.g. `mail.example.com` |
| `SES_FROM_LOCAL` | local part, default `noreply` → `noreply@mail.example.com` |
| `SES_FROM_NAME` | display name |
| `REPLY_TO` | your normal Gmail address; also used in `List-Unsubscribe` |
| `SES_CONFIG_SET`, `SNS_TOPIC_ARN`, `SQS_EVENTS_QUEUE_URL` | printed by `setup-aws` |
| `SEND_RATE_FACTOR` | fraction of SES `MaxSendRate` to use (default 0.8) |
| `MAX_WORKERS` | concurrent send threads (default 4) |

Every value can be overridden per command (`--from-domain`, `--reply-to`, `--rate`, ...).

This `.env` **overrides the ambient shell environment**, so a stale `AWS_PROFILE`
exported in your terminal cannot hijack the credentials configured here. A key left
blank (`AWS_PROFILE=`) *unsets* the variable rather than setting it to an empty string
- botocore only checks whether `AWS_PROFILE` is present, so an empty one would make it
hunt for a profile literally named `""` and fail with `ProfileNotFound`.

Set *either* `AWS_ACCESS_KEY_ID`+`AWS_SECRET_ACCESS_KEY` *or* `AWS_PROFILE`, not both:
naming a profile makes botocore ignore the key/secret variables entirely. Explicit keys
win if both are present.

`SES_FROM_DOMAIN` is the **bare domain** (`mail.example.com`), not an address - the
local part belongs in `SES_FROM_LOCAL`. `check` and `create` reject a value containing
`@` rather than building `noreply@noreply@...`.

### IAM permissions

Ready to paste into the IAM console: [`iam-policy.json`](iam-policy.json). In short:

```
ses:SendEmail, ses:SendRawEmail, ses:GetAccount, ses:GetEmailIdentity,
ses:CreateConfigurationSet, ses:CreateConfigurationSetEventDestination,
ses:UpdateConfigurationSetEventDestination,
sns:CreateTopic, sns:Subscribe, sns:ListSubscriptionsByTopic,
sqs:CreateQueue, sqs:GetQueueUrl, sqs:GetQueueAttributes, sqs:SetQueueAttributes,
sqs:ReceiveMessage, sqs:DeleteMessage
```

(`ses:Send*` and `sqs:ReceiveMessage/DeleteMessage` are all that is needed after setup.)

## 2. One-time AWS setup

Check what works before creating anything (read-only, creates nothing):

```powershell
.venv\Scripts\python.exe bulkmail.py check
```

It reports the resolved credentials, the STS identity, sandbox vs production, whether
`SES_FROM_DOMAIN` is verified, whether the configuration set has an event destination,
and whether the SQS queue is reachable — then says `ready to send` or lists what to fix.

A verified **domain identity covers all of its subdomains**, so sending from
`noreply@shorts.example.com` works when only `example.com` is registered in SES;
`check` walks up the labels and names the parent identity it found.

Then provision the event pipeline:

```powershell
.venv\Scripts\python.exe bulkmail.py setup-aws
```

Idempotently creates: SNS topic `bulkmail-events` → SQS queue `bulkmail-events`
(14-day retention) → SES configuration set `bulkmail-events` whose event destination
publishes `SEND, REJECT, BOUNCE, COMPLAINT, DELIVERY, DELIVERY_DELAY` to the topic.
It also reports whether the account is still in the **SES sandbox** (200 mails/day,
1/s, verified recipients only — request production access in the SES console) and
whether `SES_FROM_DOMAIN` is verified. Paste the three printed lines into `.env`.

## 3. Prepare inputs

**Excel** (`recipients/*.xlsx`, first sheet, header in row 1): a column named
`Email` (or `E-mail`, `Email Address`, ...) is required. Every other column becomes a
template parameter under its normalised name: `First Name` → `first_name`,
`Login URL` → `login_url`. Rows with an empty/invalid email or a duplicate (case-
insensitive) are recorded in the job as `invalid` / `empty` / `duplicate` and skipped.
The workbook is opened read-only and never modified.

**Template** (`templates/*.html`): front-matter then HTML, Jinja2 placeholders.

```
subject: {{ first_name | default('Hi') }}, your {{ product }} access is ready
preheader: One click to get started.        (optional hidden preview text)
---
<html> ... Hello {{ first_name | default('there') }} ... <a href="{{ login_url }}"> ... </html>
```

- A placeholder with no matching column is an **error** (`StrictUndefined`), caught
  at `create` time — use `| default('...')` for optional columns.
- `{% if company %}...{% endif %}` and other Jinja2 syntax work.
- The plain-text alternative is generated from the HTML automatically.
- `--param key=value` on `create` adds global parameters (row columns win).

## 4. Run a job

```powershell
$py = ".venv\Scripts\python.exe"; $bm = "bulkmail.py"

# build the job: validates, dedupes, checks the suppression list, renders every row
& $py $bm create --job product-launch --xlsx launch.xlsx --template launch.html `
      --from-name "Techy Hut" --reply-to you@gmail.com

& $py $bm preview   --job product-launch --row 2                 # writes templates/product-launch.preview.html
& $py $bm send-test --job product-launch --to you@gmail.com      # one real mail to yourself
& $py $bm send      --job product-launch --dry-run               # render all, no SES calls

& $py $bm send      --job product-launch                         # the bulk run (Ctrl+C to pause)
& $py $bm send      --job product-launch                         # ...resumes where it stopped

& $py $bm poll-events                                         # pull delivery/bounce/complaint events
& $py $bm status    --job product-launch --errors
& $py $bm report    --job product-launch                         # jobs/product-launch.xlsx (summary + per-recipient)
```

### How `send` behaves

- At start it calls `GetAccount` and derives the send rate (`MaxSendRate × SEND_RATE_FACTOR`,
  never above the SES limit even with `--rate`) and the **budget** for this run
  (`Max24HourSend − SentLast24Hours − 1 %`, or `--daily-cap` if lower). When the budget
  runs out the job stops with status `quota_exhausted`; run `send` again later — the
  SES quota is a rolling 24-hour window.
- Rows are pulled in `pending` order, marked `sending`, sent by a small thread pool
  through a token bucket, then marked `sent` (+ SES `MessageId`) or `failed`
  (+ error). Every change is committed immediately, so a crash or Ctrl+C loses nothing.
- Throttling / 5xx errors are retried with exponential back-off. Account-level errors
  (`AccountSuspended`, `SendingPaused`, `MailFromDomainNotVerified`, bad credentials)
  **abort the whole job** immediately instead of burning thousands of rows.
- After a hard kill some rows may be left in `sending` (the API call may or may not
  have gone out). `send` warns about them; add `--retry-inflight` to resend them.
- `--limit N` processes only the first N sendable rows (useful for a staged rollout).
- `reset --job X --from-status failed` moves rows back to `pending` for another try.

### Statuses

| recipient | meaning |
|---|---|
| `pending` | not sent yet |
| `sending` | handed to a worker (in-flight) |
| `sent` | SES accepted it (`message_id` set) |
| `delivered` / `delayed` / `bounced` / `complained` | from SQS events |
| `failed` | SES rejected this recipient (see `error`) |
| `render_failed` | template error for this row |
| `invalid` / `empty` / `duplicate` / `suppressed` | skipped at `create` |

Job status: `created → running → paused | quota_exhausted | aborted | completed`.

### Events and suppression

`poll-events` long-polls the SQS queue, matches each SES event to a recipient by
`MessageId` (falling back to the `job`/`rid` tags SES echoes back), records it in the
job's `event` table and updates the recipient. Permanent bounces and complaints add
the address to `jobs/suppression.sqlite3`; every later `create` skips those addresses
(`suppressed`). Manage it with `suppress list | add ADDR --reason R | remove ADDR`.
Run `poll-events --follow` in a second terminal during a big send, or once afterwards.
Run it before every `create` too: suppression is applied when a job is created, so
bounces you have not pulled yet are mailed again.

### Open and click tracking

`setup-aws` subscribes the configuration set to `OPEN` and `CLICK` as well (re-run it
on an older setup; `check` warns when they are missing). SES then adds a 1x1 pixel to
the HTML and rewrites every link through its redirect domain. Add `ses:no-track` to an
`<a>` tag to leave that link alone. Opens and clicks are stored in the `event` table but
never change a recipient's status. `status` shows `opened=`/`clicked=` (unique
recipients), and `report` adds `opens, clicks, first_open, first_click` columns.
Opens are inflated by Apple Mail Privacy Protection, which pre-loads images, so clicks
are the more reliable signal. Neither shows whether a mail landed in the spam folder.

#### Custom tracking domain

By default the rewritten links point at `r.<region>.awstrack.me`. To use your own
HTTPS domain (links then match your brand, which helps with spam filters):

```powershell
& $py $bm setup-tracking --domain track.example.com    # re-run after each step it asks for
```

Each run does the next unfinished step and stops. You'll need to add two DNS CNAMEs:

1. Request an ACM certificate in `us-east-1`, then add the **validation CNAME** it prints.
2. Create a CloudFront distribution (origin `r.<region>.awstrack.me`, no caching), then
   add **`track.example.com CNAME dxxxx.cloudfront.net`**.
3. Once `https://track.example.com/` answers like the SES origin, the config set is
   switched to it (`HttpsPolicy=REQUIRE`). It is never switched earlier, so mail sent
   in the meantime keeps working links.

The IAM user needs the `CustomTrackingDomain` statement in `iam-policy.json`.
`--http-only` skips the certificate and CloudFront (one CNAME straight to the SES
host). `--remove` goes back to awstrack.me. `check` shows the current tracking domain.

## Dashboard

```powershell
.\ui.bat            # http://localhost:8502
```

`ui/app.py` (Streamlit) reads the job databases and shows per-campaign delivery,
bounce reasons (DMARC, mailbox does not exist, blocked, ...), opens/clicks, an event
log per recipient and a rendered preview. The **Run commands** page builds any
`bulkmail.py` command for you to copy, or runs it with live output (real sends need a
confirmation tick).

Every mail carries `Reply-To: <REPLY_TO>` and
`List-Unsubscribe: <mailto:REPLY_TO?subject=unsubscribe>`, so unsubscribe requests
land in your Gmail — add them with `suppress add`.

## 5. Verifying with the SES mailbox simulator

`recipients/sample.xlsx` contains the simulator addresses, which do not count against
reputation (they do count against the daily quota):

| address | expected result |
|---|---|
| `success@simulator.amazonses.com` | `delivered` |
| `bounce@simulator.amazonses.com` | `bounced` + suppression |
| `complaint@simulator.amazonses.com` | `complained` + suppression |
| `ooto@simulator.amazonses.com` | `delivered` (auto-reply) |
| `suppressionlist@simulator.amazonses.com` | `bounced` (account suppression list) |

```powershell
& $py $bm create --job sim --xlsx sample.xlsx --template sample.html --reply-to you@gmail.com
& $py $bm send --job sim
& $py $bm poll-events --job sim
& $py $bm status --job sim
& $py $bm suppress list
```

## 6. Tests

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -t .
```

Fake SES/SQS clients cover: template parsing/rendering, Excel loading, throttling,
retry/fatal classification, the full send loop (resume, `--limit`, daily cap, per-row
failure, fatal abort, in-flight rows), event application and suppression.

## Notes for large sends

- SES production quotas are typically 50 000/day and 14/s at first and grow with
  volume; `send` reads them live, so no config change is needed as they increase.
- Warm up a new domain: start with a few hundred per day and grow; watch the bounce
  rate (< 5 %) and complaint rate (< 0.1 %) in the SES console.
- `EmailTags` (`job`, `rid`) are visible in CloudWatch / event JSON for debugging.
- Do not open the job `.sqlite3` in another tool while `send` is running.
