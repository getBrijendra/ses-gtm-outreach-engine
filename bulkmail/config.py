"""Folder-local settings.

Reads ``.env`` so the project stays
self-contained. Every value can be overridden on the CLI; the dataclass only
holds defaults.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

ROOT = Path(__file__).resolve().parent.parent
JOBS_DIR = ROOT / "jobs"
LOGS_DIR = ROOT / "logs"
TEMPLATES_DIR = ROOT / "templates"
RECIPIENTS_DIR = ROOT / "recipients"
SUPPRESSION_DB = JOBS_DIR / "suppression.sqlite3"

_ENV_LOADED = False


def load_env() -> None:
    """This folder's .env wins over the ambient shell environment.

    ``override=True`` on purpose: a stale ``AWS_PROFILE`` exported in the shell
    would otherwise silently take precedence over the credentials configured
    here (botocore drops the env-var provider once a profile is named), and the
    whole point of this folder is to be self-contained.

    A blank line in .env (``AWS_PROFILE=``) must *unset* the variable, not set
    it to "". botocore checks for presence, so an empty AWS_PROFILE makes it
    look for a profile literally named "" and raise ProfileNotFound.
    """
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    env_file = ROOT / ".env"
    load_dotenv(env_file, override=True)
    for key, value in dotenv_values(env_file).items():
        if not (value or "").strip():
            os.environ.pop(key, None)
    _ENV_LOADED = True


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


@dataclass
class Settings:
    region: str = ""
    profile: str = ""
    from_domain: str = ""
    from_local: str = "noreply"
    from_name: str = ""
    reply_to: str = ""
    config_set: str = "bulkmail-events"
    sns_topic_arn: str = ""
    sqs_queue_url: str = ""
    send_rate_factor: float = 0.8
    max_workers: int = 4
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "Settings":
        load_env()
        return cls(
            region=_env("AWS_REGION", _env("AWS_DEFAULT_REGION")),
            profile=_env("AWS_PROFILE"),
            from_domain=_env("SES_FROM_DOMAIN"),
            from_local=_env("SES_FROM_LOCAL", "noreply"),
            from_name=_env("SES_FROM_NAME"),
            reply_to=_env("REPLY_TO"),
            config_set=_env("SES_CONFIG_SET", "bulkmail-events"),
            sns_topic_arn=_env("SNS_TOPIC_ARN"),
            sqs_queue_url=_env("SQS_EVENTS_QUEUE_URL"),
            send_rate_factor=float(_env("SEND_RATE_FACTOR", "0.8") or 0.8),
            max_workers=int(_env("MAX_WORKERS", "4") or 4),
        )

    @property
    def from_addr(self) -> str:
        return f"{self.from_local}@{self.from_domain}" if self.from_domain else ""

    def domain_problem(self) -> str:
        """SES_FROM_DOMAIN must be a bare domain; the local part is SES_FROM_LOCAL."""
        d = self.from_domain
        if not d:
            return "SES_FROM_DOMAIN is not set"
        if "@" in d:
            return (f"SES_FROM_DOMAIN='{d}' contains '@' - it must be the bare domain "
                    f"(e.g. '{d.split('@')[-1]}'); the local part goes in SES_FROM_LOCAL")
        if "." not in d or d.startswith(".") or d.endswith("."):
            return f"SES_FROM_DOMAIN='{d}' does not look like a domain"
        return ""


def boto_session():
    """boto3 Session from the folder .env.

    Explicit keys win over AWS_PROFILE: naming a profile makes botocore ignore
    the key/secret env vars entirely, so mixing the two silently uses the
    profile. Pick one.
    """
    import boto3

    load_env()
    kwargs = {}
    region = _env("AWS_REGION", _env("AWS_DEFAULT_REGION"))
    if region:
        kwargs["region_name"] = region
    key, secret = _env("AWS_ACCESS_KEY_ID"), _env("AWS_SECRET_ACCESS_KEY")
    if key and secret:
        kwargs["aws_access_key_id"] = key
        kwargs["aws_secret_access_key"] = secret
        if _env("AWS_SESSION_TOKEN"):
            kwargs["aws_session_token"] = _env("AWS_SESSION_TOKEN")
    elif _env("AWS_PROFILE"):
        kwargs["profile_name"] = _env("AWS_PROFILE")
    return boto3.Session(**kwargs)
