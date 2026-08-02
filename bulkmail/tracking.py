"""Custom open/click tracking domain (e.g. track.example.com) for the config set.

HTTPS (default), staged and idempotent - re-run until it reports done:

    1. ACM certificate for the domain in us-east-1 (CloudFront only reads certs
       there), validated by a DNS CNAME you add at your DNS host.
    2. CloudFront distribution: alias = the domain, origin = SES's regional
       tracking host r.<region>.awstrack.me (HTTPS, no caching, Host header
       not forwarded so the origin's own certificate still matches).
    3. DNS CNAME  domain -> dxxxx.cloudfront.net  (you add it).
    4. Only once https://domain answers like the SES origin does, point the
       configuration set at it. Switching earlier would put dead links into
       every mail sent in the meantime.

HTTP mode skips 1-2: CNAME the domain straight to r.<region>.awstrack.me.
Plain-http links get browser warnings and look worse to spam filters.
"""
from __future__ import annotations

import socket
import ssl
import time
import urllib.error
import urllib.request

from botocore.exceptions import ClientError

# AWS managed CloudFront policies (fixed ids, same in every account)
CACHING_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
ALL_VIEWER_EXCEPT_HOST_HEADER = "b689b0a8-53d0-40ab-baf2-68738e2966ac"
ORIGIN_ID = "ses-awstrack"


def awstrack_host(region: str) -> str:
    return f"r.{region}.awstrack.me"


def _code(e: ClientError) -> str:
    return e.response.get("Error", {}).get("Code", "")


# --------------------------------------------------------------------------- ACM
def find_or_request_cert(acm, domain: str) -> str:
    """ARN of a usable (issued or pending) certificate for exactly ``domain``."""
    pages = acm.get_paginator("list_certificates").paginate(
        CertificateStatuses=["ISSUED", "PENDING_VALIDATION"])
    for page in pages:
        for c in page.get("CertificateSummaryList", []):
            if c.get("DomainName") == domain:
                return c["CertificateArn"]
    token = "bulkmail" + "".join(ch for ch in domain if ch.isalnum())[:24]
    return acm.request_certificate(DomainName=domain, ValidationMethod="DNS",
                                   IdempotencyToken=token)["CertificateArn"]


def cert_state(acm, arn: str, wait_s: float = 20.0) -> tuple[str, dict | None]:
    """-> (status, validation CNAME {Name, Value} or None). ACM fills the
    record in a few seconds after the request, so wait briefly for it."""
    deadline = time.monotonic() + wait_s
    while True:
        c = acm.describe_certificate(CertificateArn=arn)["Certificate"]
        opts = c.get("DomainValidationOptions") or [{}]
        rec = opts[0].get("ResourceRecord")
        if rec or c["Status"] != "PENDING_VALIDATION" or time.monotonic() >= deadline:
            return c["Status"], rec
        time.sleep(2)


# --------------------------------------------------------------------------- CloudFront
def distribution_config(domain: str, cert_arn: str, origin: str) -> dict:
    return {
        "CallerReference": f"bulkmail-track-{domain}",
        "Aliases": {"Quantity": 1, "Items": [domain]},
        "Comment": f"SES open/click tracking for {domain}",
        "Enabled": True,
        "Origins": {"Quantity": 1, "Items": [{
            "Id": ORIGIN_ID,
            "DomainName": origin,
            "CustomOriginConfig": {
                "HTTPPort": 80, "HTTPSPort": 443, "OriginProtocolPolicy": "https-only",
                "OriginSslProtocols": {"Quantity": 1, "Items": ["TLSv1.2"]},
                "OriginReadTimeout": 30, "OriginKeepaliveTimeout": 5,
            },
        }]},
        "DefaultCacheBehavior": {
            "TargetOriginId": ORIGIN_ID,
            "ViewerProtocolPolicy": "redirect-to-https",
            "AllowedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"],
                               "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]}},
            "Compress": False,
            "CachePolicyId": CACHING_DISABLED,
            "OriginRequestPolicyId": ALL_VIEWER_EXCEPT_HOST_HEADER,
        },
        "ViewerCertificate": {"ACMCertificateArn": cert_arn, "SSLSupportMethod": "sni-only",
                              "MinimumProtocolVersion": "TLSv1.2_2021"},
        "PriceClass": "PriceClass_All",
        "HttpVersion": "http2and3",
        "IsIPV6Enabled": True,
    }


def find_distribution(cf, domain: str) -> dict | None:
    for page in cf.get_paginator("list_distributions").paginate():
        for d in (page.get("DistributionList") or {}).get("Items", []) or []:
            if domain in ((d.get("Aliases") or {}).get("Items") or []):
                return d
    return None


def find_or_create_distribution(cf, domain: str, cert_arn: str, origin: str) -> dict:
    """-> {Id, DomainName, Status}."""
    d = find_distribution(cf, domain)
    if d is None:
        d = cf.create_distribution(DistributionConfig=distribution_config(domain, cert_arn, origin))["Distribution"]
    return {"Id": d["Id"], "DomainName": d["DomainName"], "Status": d["Status"]}


# --------------------------------------------------------------------------- probes
def probe(url: str, timeout: float = 10.0) -> tuple[int | None, str]:
    """-> (http status | None, note). Certificate errors count as failure."""
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "bulkmail-setup"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        return e.code, (e.headers.get("x-cache") or "")
    except (urllib.error.URLError, ssl.SSLError, socket.timeout, OSError) as e:
        return None, str(getattr(e, "reason", e))


def domain_serves_like_origin(domain: str, origin: str, scheme: str = "https") -> tuple[bool, str]:
    """SES's tracking host answers a bare GET with a fixed status (400 today);
    the custom domain must answer the same way over a valid certificate."""
    want, _ = probe(f"https://{origin}/")
    got, note = probe(f"{scheme}://{domain}/")
    if got is None:
        return False, f"{scheme}://{domain}/ unreachable ({note})"
    if want is not None and got != want:
        return False, f"{scheme}://{domain}/ answered {got}, SES origin answers {want} {note}".strip()
    return True, f"{scheme}://{domain}/ answers {got} like {origin}"


# --------------------------------------------------------------------------- SES
def current_tracking(sesv2, config_set: str) -> dict:
    return sesv2.get_configuration_set(ConfigurationSetName=config_set).get("TrackingOptions") or {}


def apply_tracking(sesv2, config_set: str, domain: str, https_policy: str) -> None:
    sesv2.put_configuration_set_tracking_options(
        ConfigurationSetName=config_set, CustomRedirectDomain=domain, HttpsPolicy=https_policy)


def remove_tracking(session, config_set: str) -> None:
    """Back to SES's default awstrack.me links (only the v1 API can delete)."""
    session.client("ses").delete_configuration_set_tracking_options(ConfigurationSetName=config_set)


# --------------------------------------------------------------------------- driver
def run_setup_tracking(session, *, domain: str, config_set: str, http_only: bool = False,
                       out=print) -> bool:
    """One pass of the staged setup. Returns True once SES uses the domain."""
    region = session.region_name
    origin = awstrack_host(region)
    sesv2 = session.client("sesv2")
    cur = current_tracking(sesv2, config_set)
    out(f"config set '{config_set}' tracking domain now: {cur.get('CustomRedirectDomain') or 'SES default (awstrack.me)'}")

    if http_only:
        ok, note = domain_serves_like_origin(domain, origin, scheme="http")
        if not ok:
            out(f"\n[1/2] add this DNS record, then re-run:\n      {domain}  CNAME  {origin}\n      ({note})")
            return False
        out(f"[1/2] DNS ok: {note}")
        apply_tracking(sesv2, config_set, domain, "OPTIONAL")
        out(f"[2/2] SES now rewrites links/pixels to http://{domain}/")
        return True

    acm = session.client("acm", region_name="us-east-1")
    cert_arn = find_or_request_cert(acm, domain)
    status, rec = cert_state(acm, cert_arn)
    out(f"[1/4] certificate {cert_arn.rsplit('/', 1)[-1]} (us-east-1): {status}")
    if status != "ISSUED":
        if rec:
            out(f"\n      add this DNS record (validates the certificate; keep it for renewals):\n"
                f"      {rec['Name'].rstrip('.')}  CNAME  {rec['Value'].rstrip('.')}\n"
                f"      then re-run - ACM usually issues within 5-30 minutes of the record going live.")
        elif status != "PENDING_VALIDATION":
            out(f"      ! certificate is {status} - delete it in the ACM console (us-east-1) and re-run")
        else:
            out("      validation record not ready yet - re-run in a minute")
        return False

    cf = session.client("cloudfront")
    dist = find_or_create_distribution(cf, domain, cert_arn, origin)
    out(f"[2/4] CloudFront {dist['Id']} ({dist['DomainName']}): {dist['Status']}")

    ok, note = domain_serves_like_origin(domain, origin)
    if not ok:
        out(f"\n[3/4] add this DNS record, then re-run:\n      {domain}  CNAME  {dist['DomainName']}\n      ({note})")
        if dist["Status"] != "Deployed":
            out("      CloudFront is still deploying (5-15 min) - that alone can cause this.")
        return False
    out(f"[3/4] DNS + HTTPS ok: {note}")

    try:
        apply_tracking(sesv2, config_set, domain, "REQUIRE")
    except ClientError as e:
        out(f"[4/4] ! SES refused the domain: {_code(e)}: {e.response['Error'].get('Message', '')}")
        out("      SES requires the tracking domain (or its parent) to be a verified identity in "
            f"{region}.")
        return False
    out(f"[4/4] SES now rewrites links/pixels to https://{domain}/ - send a test and click a link")
    return True
