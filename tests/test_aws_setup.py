"""Provisioning calls checked against the real botocore service models.

``Stubber`` validates parameter names/shapes exactly as AWS would, so a typo
like ``create_queue(Name=...)`` (SNS's parameter, not SQS's) fails here instead
of halfway through a live setup run. No network access.
"""
from __future__ import annotations

import json
import unittest

import boto3
from botocore.stub import ANY, Stubber

from . import helpers  # noqa: F401  (adds the package root to sys.path)
from bulkmail.aws_setup import (EVENT_TYPES, ensure_config_set, ensure_queue,
                                ensure_subscription, ensure_topic)

REGION = "ap-south-1"
TOPIC_ARN = f"arn:aws:sns:{REGION}:111122223333:bulkmail-events"
QUEUE_ARN = f"arn:aws:sqs:{REGION}:111122223333:bulkmail-events"
QUEUE_URL = f"https://sqs.{REGION}.amazonaws.com/111122223333/bulkmail-events"


def _client(service):
    return boto3.client(service, region_name=REGION, aws_access_key_id="x",
                        aws_secret_access_key="y")


class ProvisioningTests(unittest.TestCase):
    def test_ensure_topic(self):
        sns = _client("sns")
        with Stubber(sns) as stub:
            stub.add_response("create_topic", {"TopicArn": TOPIC_ARN}, {"Name": "bulkmail-events"})
            self.assertEqual(ensure_topic(sns, "bulkmail-events"), TOPIC_ARN)
            stub.assert_no_pending_responses()

    def test_ensure_queue_creates_and_sets_policy(self):
        sqs = _client("sqs")
        with Stubber(sqs) as stub:
            stub.add_response("create_queue", {"QueueUrl": QUEUE_URL},
                              {"QueueName": "bulkmail-events", "Attributes": ANY})
            stub.add_response("get_queue_attributes", {"Attributes": {"QueueArn": QUEUE_ARN}},
                              {"QueueUrl": QUEUE_URL, "AttributeNames": ["QueueArn", "Policy"]})
            stub.add_response("set_queue_attributes", {}, {"QueueUrl": QUEUE_URL, "Attributes": ANY})
            url, arn = ensure_queue(sqs, "bulkmail-events", TOPIC_ARN)
            self.assertEqual((url, arn), (QUEUE_URL, QUEUE_ARN))
            stub.assert_no_pending_responses()

    def test_ensure_queue_reuses_existing(self):
        sqs = _client("sqs")
        policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{"Sid": "AllowSnsPublish", "Effect": "Allow",
                           "Principal": {"Service": "sns.amazonaws.com"},
                           "Action": "sqs:SendMessage", "Resource": QUEUE_ARN,
                           "Condition": {"ArnEquals": {"aws:SourceArn": TOPIC_ARN}}}]})
        with Stubber(sqs) as stub:
            stub.add_client_error("create_queue", service_error_code="QueueAlreadyExists")
            stub.add_response("get_queue_url", {"QueueUrl": QUEUE_URL}, {"QueueName": "bulkmail-events"})
            stub.add_response("get_queue_attributes",
                              {"Attributes": {"QueueArn": QUEUE_ARN, "Policy": policy}},
                              {"QueueUrl": QUEUE_URL, "AttributeNames": ["QueueArn", "Policy"]})
            # policy already correct -> no set_queue_attributes call
            self.assertEqual(ensure_queue(sqs, "bulkmail-events", TOPIC_ARN)[0], QUEUE_URL)
            stub.assert_no_pending_responses()

    def test_ensure_subscription_is_idempotent(self):
        sns = _client("sns")
        with Stubber(sns) as stub:
            stub.add_response("list_subscriptions_by_topic",
                              {"Subscriptions": [{"Protocol": "sqs", "Endpoint": QUEUE_ARN,
                                                  "SubscriptionArn": "sub-1"}]},
                              {"TopicArn": TOPIC_ARN})
            self.assertEqual(ensure_subscription(sns, TOPIC_ARN, QUEUE_ARN), "sub-1")
            stub.assert_no_pending_responses()

    def test_ensure_subscription_creates_when_missing(self):
        sns = _client("sns")
        with Stubber(sns) as stub:
            stub.add_response("list_subscriptions_by_topic", {"Subscriptions": []}, {"TopicArn": TOPIC_ARN})
            stub.add_response("subscribe", {"SubscriptionArn": "sub-2"},
                              {"TopicArn": TOPIC_ARN, "Protocol": "sqs", "Endpoint": QUEUE_ARN,
                               "ReturnSubscriptionArn": True})
            self.assertEqual(ensure_subscription(sns, TOPIC_ARN, QUEUE_ARN), "sub-2")
            stub.assert_no_pending_responses()

    def test_ensure_config_set_new(self):
        ses = _client("sesv2")
        with Stubber(ses) as stub:
            stub.add_response("create_configuration_set", {}, {"ConfigurationSetName": "cs"})
            stub.add_response("create_configuration_set_event_destination", {},
                              {"ConfigurationSetName": "cs", "EventDestinationName": "sns-events",
                               "EventDestination": {"Enabled": True, "MatchingEventTypes": EVENT_TYPES,
                                                    "SnsDestination": {"TopicArn": TOPIC_ARN}}})
            ensure_config_set(ses, "cs", TOPIC_ARN)
            stub.assert_no_pending_responses()

    def test_ensure_config_set_updates_existing(self):
        ses = _client("sesv2")
        with Stubber(ses) as stub:
            stub.add_client_error("create_configuration_set", service_error_code="AlreadyExistsException")
            stub.add_client_error("create_configuration_set_event_destination",
                                  service_error_code="AlreadyExistsException")
            stub.add_response("update_configuration_set_event_destination", {},
                              {"ConfigurationSetName": "cs", "EventDestinationName": "sns-events",
                               "EventDestination": ANY})
            ensure_config_set(ses, "cs", TOPIC_ARN)
            stub.assert_no_pending_responses()


if __name__ == "__main__":
    unittest.main()
