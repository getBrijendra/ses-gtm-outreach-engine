"""Custom tracking domain setup, checked against the real botocore models (no network)."""
from __future__ import annotations

import unittest
from unittest import mock

import boto3
from botocore.stub import ANY, Stubber

from . import helpers  # noqa: F401  (adds the package root to sys.path)
from bulkmail import tracking

DOMAIN = "track.example.com"
CERT = "arn:aws:acm:us-east-1:111122223333:certificate/abc-123"
ORIGIN = "r.ap-south-1.awstrack.me"
CF_HOST = "d111111abcdef8.cloudfront.net"


def _client(service, region="ap-south-1"):
    return boto3.client(service, region_name=region, aws_access_key_id="x", aws_secret_access_key="y")


def _cert(status, record=True):
    opt = {"DomainName": DOMAIN}
    if record:
        opt["ResourceRecord"] = {"Name": f"_x1.{DOMAIN}.", "Type": "CNAME", "Value": "_y2.acm-validations.aws."}
    return {"Certificate": {"CertificateArn": CERT, "DomainName": DOMAIN, "Status": status,
                            "DomainValidationOptions": [opt]}}


class FakeSession:
    region_name = "ap-south-1"

    def __init__(self, clients):
        self.clients = clients

    def client(self, name, region_name=None):
        return self.clients[name]


class TrackingUnitTests(unittest.TestCase):
    def test_request_cert_when_none_exists(self):
        acm = _client("acm", "us-east-1")
        with Stubber(acm) as stub:
            stub.add_response("list_certificates", {"CertificateSummaryList": []},
                              {"CertificateStatuses": ["ISSUED", "PENDING_VALIDATION"]})
            stub.add_response("request_certificate", {"CertificateArn": CERT},
                              {"DomainName": DOMAIN, "ValidationMethod": "DNS", "IdempotencyToken": ANY})
            self.assertEqual(tracking.find_or_request_cert(acm, DOMAIN), CERT)
            stub.assert_no_pending_responses()

    def test_reuse_existing_cert(self):
        acm = _client("acm", "us-east-1")
        with Stubber(acm) as stub:
            stub.add_response("list_certificates", {"CertificateSummaryList": [
                {"CertificateArn": CERT.replace("abc", "zzz"), "DomainName": "x.example.com"},
                {"CertificateArn": CERT, "DomainName": DOMAIN}]},
                {"CertificateStatuses": ["ISSUED", "PENDING_VALIDATION"]})
            self.assertEqual(tracking.find_or_request_cert(acm, DOMAIN), CERT)

    def test_create_distribution_config_is_valid(self):
        cf = _client("cloudfront", "us-east-1")
        dist = {"Id": "E123", "ARN": "arn:aws:cloudfront::111122223333:distribution/E123",
                "Status": "InProgress", "LastModifiedTime": "2026-01-01T00:00:00Z",
                "InProgressInvalidationBatches": 0, "DomainName": CF_HOST,
                "ActiveTrustedSigners": {"Enabled": False, "Quantity": 0},
                "DistributionConfig": tracking.distribution_config(DOMAIN, CERT, ORIGIN)}
        with Stubber(cf) as stub:
            stub.add_response("list_distributions", {"DistributionList": {
                "Marker": "", "MaxItems": 100, "IsTruncated": False, "Quantity": 0}}, {})
            # Stubber validates DistributionConfig against the CloudFront model
            stub.add_response("create_distribution", {"Distribution": dist},
                              {"DistributionConfig": tracking.distribution_config(DOMAIN, CERT, ORIGIN)})
            d = tracking.find_or_create_distribution(cf, DOMAIN, CERT, ORIGIN)
        self.assertEqual(d, {"Id": "E123", "DomainName": CF_HOST, "Status": "InProgress"})
        cfg = tracking.distribution_config(DOMAIN, CERT, ORIGIN)
        self.assertEqual(cfg["Origins"]["Items"][0]["DomainName"], ORIGIN)
        self.assertEqual(cfg["DefaultCacheBehavior"]["OriginRequestPolicyId"],
                         tracking.ALL_VIEWER_EXCEPT_HOST_HEADER)

    def test_apply_tracking_params(self):
        ses = _client("sesv2")
        with Stubber(ses) as stub:
            stub.add_response("put_configuration_set_tracking_options", {},
                              {"ConfigurationSetName": "cs", "CustomRedirectDomain": DOMAIN,
                               "HttpsPolicy": "REQUIRE"})
            tracking.apply_tracking(ses, "cs", DOMAIN, "REQUIRE")
            stub.assert_no_pending_responses()


class StagedSetupTests(unittest.TestCase):
    """Each run stops at the first unfinished step and never switches SES early."""

    def _run(self, cert_status, dns_ok, dist_status="Deployed"):
        ses, acm, cf = _client("sesv2"), _client("acm", "us-east-1"), _client("cloudfront", "us-east-1")
        out = []
        with Stubber(ses) as s_ses, Stubber(acm) as s_acm, Stubber(cf) as s_cf:
            s_ses.add_response("get_configuration_set", {"ConfigurationSetName": "cs"}, {"ConfigurationSetName": "cs"})
            s_acm.add_response("list_certificates", {"CertificateSummaryList": [
                {"CertificateArn": CERT, "DomainName": DOMAIN}]},
                {"CertificateStatuses": ["ISSUED", "PENDING_VALIDATION"]})
            s_acm.add_response("describe_certificate", _cert(cert_status), {"CertificateArn": CERT})
            if cert_status == "ISSUED":
                if dns_ok:
                    s_ses.add_response("put_configuration_set_tracking_options", {},
                                       {"ConfigurationSetName": "cs", "CustomRedirectDomain": DOMAIN,
                                        "HttpsPolicy": "REQUIRE"})
            session = FakeSession({"sesv2": ses, "acm": acm, "cloudfront": cf})
            with mock.patch.object(tracking, "domain_serves_like_origin",
                                   return_value=(dns_ok, "probe")):
                # a full DistributionSummary has ~25 required fields; the lookup itself
                # is covered by test_create_distribution_config_is_valid
                existing = {"Id": "E123", "DomainName": CF_HOST, "Status": dist_status}
                with mock.patch.object(tracking, "find_distribution", return_value=existing):
                    done = tracking.run_setup_tracking(session, domain=DOMAIN, config_set="cs", out=out.append)
            for st in (s_ses, s_acm, s_cf):
                st.assert_no_pending_responses()
        return done, "\n".join(out)

    def test_stops_for_cert_validation(self):
        done, out = self._run("PENDING_VALIDATION", dns_ok=False)
        self.assertFalse(done)
        self.assertIn(f"_x1.{DOMAIN}  CNAME  _y2.acm-validations.aws", out)

    def test_stops_for_domain_cname(self):
        done, out = self._run("ISSUED", dns_ok=False, dist_status="InProgress")
        self.assertFalse(done)
        self.assertIn(f"{DOMAIN}  CNAME  {CF_HOST}", out)
        self.assertIn("still deploying", out)

    def test_switches_ses_when_domain_serves(self):
        done, out = self._run("ISSUED", dns_ok=True)
        self.assertTrue(done)
        self.assertIn(f"https://{DOMAIN}/", out)


if __name__ == "__main__":
    unittest.main()
