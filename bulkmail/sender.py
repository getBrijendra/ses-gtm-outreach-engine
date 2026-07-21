"""Build the MIME message and hand it to SES v2.

Raw MIME is used (instead of SES "Simple" content) so we control every header:
From with display name, Reply-To, List-Unsubscribe, and a proper
multipart/alternative with a text part. ``EmailTags`` carry the job name and
recipient id so events can be matched even if the message id is lost.
"""
from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from botocore.exceptions import BotoCoreError, ClientError, EndpointConnectionError

log = logging.getLogger("bulkmail.sender")

# error codes that mean "slow down and try again"
RETRYABLE = {
    "Throttling", "ThrottlingException", "TooManyRequestsException", "LimitExceededException",
    "ServiceUnavailable", "ServiceUnavailableException", "InternalFailure",
    "RequestTimeout", "RequestTimeoutException", "SendingQuotaExceededException",
}
# error codes that mean "the whole account/config is broken; stop the job"
FATAL = {
    "AccountSuspendedException", "SendingPausedException", "MailFromDomainNotVerifiedException",
    "AccessDeniedException", "UnrecognizedClientException", "InvalidClientTokenId",
    "SignatureDoesNotMatch", "ExpiredToken", "ExpiredTokenException",
}
# error codes/messages that mean "this recipient only"
PER_RECIPIENT_HINTS = ("Email address is not verified", "Illegal address", "Invalid email",
                       "not valid", "suppression list", "on the suppression")


class FatalSendError(RuntimeError):
    """Raised when continuing the job would just burn rows."""


@dataclass
class SendResult:
    ok: bool
    message_id: str = ""
    error: str = ""
    error_code: str = ""


def build_mime(*, from_addr: str, from_name: str, to_addr: str, reply_to: str, subject: str,
               html: str, text: str, unsubscribe_mailto: str | None = None,
               extra_headers: dict | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((from_name, from_addr)) if from_name else from_addr
    msg["To"] = to_addr
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    if unsubscribe_mailto:
        msg["List-Unsubscribe"] = f"<mailto:{unsubscribe_mailto}?subject=unsubscribe>"
    msg["Message-ID"] = make_msgid(domain=from_addr.split("@", 1)[-1])
    msg["Precedence"] = "bulk"
    for k, v in (extra_headers or {}).items():
        msg[k] = v
    msg.set_content(text, subtype="plain", charset="utf-8")
    msg.add_alternative(html, subtype="html", charset="utf-8")
    return msg


class SesSender:
    def __init__(self, client, *, config_set: str | None, job_name: str,
                 max_retries: int = 5, base_backoff: float = 1.0, sleep=time.sleep):
        self.client = client
        self.config_set = config_set or None
        self.job_name = job_name
        self.max_retries = max_retries
        self.base_backoff = base_backoff
        self._sleep = sleep

    def send(self, msg: EmailMessage, rid: int | str) -> SendResult:
        kwargs = {
            "Content": {"Raw": {"Data": msg.as_bytes()}},
            "EmailTags": [
                {"Name": "job", "Value": _tag(self.job_name)},
                {"Name": "rid", "Value": _tag(str(rid))},
            ],
        }
        if self.config_set:
            kwargs["ConfigurationSetName"] = self.config_set

        attempt = 0
        while True:
            attempt += 1
            try:
                resp = self.client.send_email(**kwargs)
                return SendResult(ok=True, message_id=resp.get("MessageId", ""))
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "ClientError")
                text = e.response.get("Error", {}).get("Message", str(e))
                if code in FATAL:
                    raise FatalSendError(f"{code}: {text}") from e
                if code in RETRYABLE and attempt <= self.max_retries:
                    self._backoff(attempt, code)
                    continue
                if code == "MessageRejected" and not any(h in text for h in PER_RECIPIENT_HINTS):
                    # e.g. sandbox + unverified sender: every row would fail identically
                    if "not verified" in text.lower() and "@" in text and _mentions_sender(text, msg):
                        raise FatalSendError(f"{code}: {text}") from e
                return SendResult(ok=False, error=f"{code}: {text}"[:1000], error_code=code)
            except (EndpointConnectionError, BotoCoreError) as e:
                if attempt <= self.max_retries:
                    self._backoff(attempt, type(e).__name__)
                    continue
                return SendResult(ok=False, error=f"{type(e).__name__}: {e}"[:1000],
                                  error_code=type(e).__name__)

    def _backoff(self, attempt: int, why: str):
        delay = min(60.0, self.base_backoff * (2 ** (attempt - 1))) * (0.5 + random.random())
        log.warning("SES %s - retry %d/%d in %.1fs", why, attempt, self.max_retries, delay)
        self._sleep(delay)


def _tag(v: str) -> str:
    """SES tag values: ASCII letters, digits, _ and - only, max 256."""
    return "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "_-")) else "_" for ch in v)[:256] or "x"


def _mentions_sender(text: str, msg: EmailMessage) -> bool:
    frm = str(msg["From"])
    addr = frm[frm.rfind("<") + 1: frm.rfind(">")] if "<" in frm else frm
    return addr.lower() in text.lower()
