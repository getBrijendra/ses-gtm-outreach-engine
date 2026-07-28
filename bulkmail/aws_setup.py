"""Idempotent provisioning of the event pipeline:

    SES configuration set --(event destination)--> SNS topic --> SQS queue

Also checks the sending identity and prints the ``.env`` lines to paste.
Requires IAM permissions for ses:*ConfigurationSet*, ses:GetEmailIdentity,
ses:GetAccount, sns:CreateTopic/Subscribe/GetTopicAttributes,
sqs:CreateQueue/GetQueueAttributes/SetQueueAttributes.
"""
from __future__ import annotations

import json
import logging

from botocore.exceptions import ClientError

log = logging.getLogger("bulkmail.setup")

# OPEN / CLICK turn on SES engagement tracking: SES adds a 1x1 pixel to HTML
# bodies and rewrites links through its redirect domain for mail sent with
# this configuration set. Add ses:no-track to an <a> to leave it untouched.
EVENT_TYPES = ["SEND", "REJECT", "BOUNCE", "COMPLAINT", "DELIVERY", "DELIVERY_DELAY",
               "OPEN", "CLICK"]


def _code(e: ClientError) -> str:
    return e.response.get("Error", {}).get("Code", "")


def ensure_topic(sns, name: str) -> str:
    return sns.create_topic(Name=name)["TopicArn"]          # idempotent by name


def ensure_queue(sqs, name: str, topic_arn: str) -> str:
    try:
        url = sqs.create_queue(QueueName=name, Attributes={
            "MessageRetentionPeriod": str(14 * 24 * 3600),     # keep events 14 days
            "VisibilityTimeout": "60",
            "ReceiveMessageWaitTimeSeconds": "20",
        })["QueueUrl"]
    except ClientError as e:
        if _code(e) != "QueueAlreadyExists":
            raise
        url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
    attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn", "Policy"])["Attributes"]
    arn = attrs["QueueArn"]
    policy = {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "AllowSnsPublish",
            "Effect": "Allow",
            "Principal": {"Service": "sns.amazonaws.com"},
            "Action": "sqs:SendMessage",
            "Resource": arn,
            "Condition": {"ArnEquals": {"aws:SourceArn": topic_arn}},
        }],
    }
    if json.loads(attrs.get("Policy", "{}")) != policy:
        sqs.set_queue_attributes(QueueUrl=url, Attributes={"Policy": json.dumps(policy)})
    return url, arn


def ensure_subscription(sns, topic_arn: str, queue_arn: str) -> str:
    subs = sns.list_subscriptions_by_topic(TopicArn=topic_arn).get("Subscriptions", [])
    for s in subs:
        if s.get("Protocol") == "sqs" and s.get("Endpoint") == queue_arn:
            return s["SubscriptionArn"]
    return sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=queue_arn,
                         ReturnSubscriptionArn=True)["SubscriptionArn"]


def ensure_config_set(sesv2, name: str, topic_arn: str) -> None:
    try:
        sesv2.create_configuration_set(ConfigurationSetName=name)
    except ClientError as e:
        if _code(e) != "AlreadyExistsException":
            raise
    dest_name = "sns-events"
    dest = {"Enabled": True, "MatchingEventTypes": EVENT_TYPES,
            "SnsDestination": {"TopicArn": topic_arn}}
    try:
        sesv2.create_configuration_set_event_destination(
            ConfigurationSetName=name, EventDestinationName=dest_name, EventDestination=dest)
    except ClientError as e:
        if _code(e) != "AlreadyExistsException":
            raise
        sesv2.update_configuration_set_event_destination(
            ConfigurationSetName=name, EventDestinationName=dest_name, EventDestination=dest)


def check_identity(sesv2, domain: str) -> dict:
    """Is ``domain`` sendable?

    A verified domain identity also covers its subdomains, so `mail.example.com`
    is sendable when only `example.com` is registered. Walk up the labels and
    report which identity actually covers the address.
    """
    labels = domain.split(".")
    candidates = [".".join(labels[i:]) for i in range(len(labels) - 1)]
    for candidate in candidates:
        try:
            ident = sesv2.get_email_identity(EmailIdentity=candidate)
        except ClientError as e:
            if _code(e) == "NotFoundException":
                continue
            raise
        dkim = ident.get("DkimAttributes", {})
        mail_from = ident.get("MailFromAttributes", {}) or {}
        return {
            "exists": True,
            "identity": candidate,
            "inherited": candidate != domain,
            "verified": bool(ident.get("VerifiedForSendingStatus")),
            "dkim_status": dkim.get("Status"),
            "dkim_tokens": dkim.get("Tokens", []),
            "mail_from": mail_from.get("MailFromDomain"),
            "mail_from_status": mail_from.get("MailFromDomainStatus"),
        }
    return {"exists": False, "identity": None, "tried": candidates}


def account_summary(sesv2) -> dict:
    acct = sesv2.get_account()
    q = acct.get("SendQuota", {})
    return {
        "production": bool(acct.get("ProductionAccessEnabled")),
        "sending_enabled": bool(acct.get("SendingEnabled")),
        "max_send_rate": q.get("MaxSendRate"),
        "max_24h": q.get("Max24HourSend"),
        "sent_24h": q.get("SentLast24Hours"),
    }


def run_setup(session, *, config_set: str, topic_name: str, queue_name: str,
              from_domain: str, out=print) -> dict:
    sesv2 = session.client("sesv2")
    sns = session.client("sns")
    sqs = session.client("sqs")

    out(f"region: {session.region_name}")
    acct = account_summary(sesv2)
    out(f"SES account: production={acct['production']} sending={acct['sending_enabled']} "
        f"rate={acct['max_send_rate']}/s  24h={acct['sent_24h']}/{acct['max_24h']}")
    if not acct["production"]:
        out("  ! account is in the SES SANDBOX: only verified recipients, 200/day, 1/s")

    if from_domain:
        ident = check_identity(sesv2, from_domain)
        if not ident["exists"]:
            out(f"  ! no identity in SES {session.region_name} covers '{from_domain}'")
        else:
            via = f" (via parent identity '{ident['identity']}')" if ident["inherited"] else ""
            out(f"identity {from_domain}: verified={ident['verified']} dkim={ident['dkim_status']}{via}")

    topic_arn = ensure_topic(sns, topic_name)
    out(f"SNS topic:   {topic_arn}")
    queue_url, queue_arn = ensure_queue(sqs, queue_name, topic_arn)
    out(f"SQS queue:   {queue_url}")
    sub_arn = ensure_subscription(sns, topic_arn, queue_arn)
    out(f"subscription {sub_arn}")
    ensure_config_set(sesv2, config_set, topic_arn)
    out(f"SES config set '{config_set}' -> SNS ({', '.join(EVENT_TYPES)})")

    out("\nPaste into .env:")
    out(f"SES_CONFIG_SET={config_set}")
    out(f"SNS_TOPIC_ARN={topic_arn}")
    out(f"SQS_EVENTS_QUEUE_URL={queue_url}")
    return {"topic_arn": topic_arn, "queue_url": queue_url, "config_set": config_set, "account": acct}
