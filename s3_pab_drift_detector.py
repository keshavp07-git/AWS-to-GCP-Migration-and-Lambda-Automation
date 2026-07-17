"""
S3 Public Access Block Drift Detector - AWS Lambda

Alerts on Slack when an S3 bucket's Public Access Block (PAB) gets
weakened or removed, or when a bucket policy/ACL grants public access.
Supports two trigger modes from the same handler:

  1. REAL-TIME (recommended): EventBridge rule matching CloudTrail
     management events for:
       s3.amazonaws.com / PutBucketPublicAccessBlock
       s3.amazonaws.com / DeleteBucketPublicAccessBlock
       s3.amazonaws.com / PutBucketPolicy
       s3.amazonaws.com / PutBucketAcl
     Fires within seconds of the change. Event pattern:
       {
         "source": ["aws.s3"],
         "detail-type": ["AWS API Call via CloudTrail"],
         "detail": {
           "eventSource": ["s3.amazonaws.com"],
           "eventName": [
             "PutBucketPublicAccessBlock",
             "DeleteBucketPublicAccessBlock",
             "PutBucketPolicy",
             "PutBucketAcl"
           ]
         }
       }
     (Requires a CloudTrail trail that logs S3 management events —
     EventBridge only sees CloudTrail events if a trail exists.)

  2. SCHEDULED SWEEP (safety net): a plain EventBridge cron rule with
     no "detail" in the event triggers a full-account scan, catching
     any drift the real-time path missed (e.g. trail gaps, changes
     made before the trail existed, cross-account bucket policy edits).
     Example weekly sweep, Monday 8:00 AM IST (2:30 AM UTC):
       cron(30 2 ? * MON *)

Environment variables:
  SLACK_WEBHOOK_URL   Slack Incoming Webhook URL (required)
  EXPECT_FULL_BLOCK   "true" to require all 4 PAB settings enabled as
                       the secure baseline (default: "true")

IAM permissions needed:
  s3:GetBucketPublicAccessBlock, s3:GetBucketPolicyStatus,
  s3:ListAllMyBuckets, s3:GetBucketLocation
"""

import os
import json
import urllib.request
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

SLACK_WEBHOOK_URL = os.environ["SLACK_WEBHOOK_URL"]
EXPECT_FULL_BLOCK = os.environ.get("EXPECT_FULL_BLOCK", "true").lower() == "true"

REQUIRED_PAB_SETTINGS = [
    "BlockPublicAcls",
    "IgnorePublicAcls",
    "BlockPublicPolicy",
    "RestrictPublicBuckets",
]

s3 = boto3.client("s3")


def get_pab_status(bucket_name):
    """Returns dict of PAB settings, or None if no PAB config exists at all
    (which itself means the bucket is unprotected)."""
    try:
        resp = s3.get_public_access_block(Bucket=bucket_name)
        return resp["PublicAccessBlockConfiguration"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "NoSuchPublicAccessBlockConfiguration":
            return None
        raise


def is_policy_public(bucket_name):
    try:
        resp = s3.get_bucket_policy_status(Bucket=bucket_name)
        return resp["PolicyStatus"]["IsPublic"]
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchBucketPolicy", "NoSuchBucket"):
            return False
        raise


def evaluate_bucket(bucket_name):
    """Returns a finding dict if the bucket has drifted from the secure
    baseline, else None."""
    pab = get_pab_status(bucket_name)
    policy_is_public = is_policy_public(bucket_name)

    issues = []
    if pab is None:
        issues.append("no Public Access Block configuration present")
    elif EXPECT_FULL_BLOCK:
        disabled = [s for s in REQUIRED_PAB_SETTINGS if not pab.get(s, False)]
        if disabled:
            issues.append(f"PAB settings disabled: {', '.join(disabled)}")

    if policy_is_public:
        issues.append("bucket policy/ACL grants public access")

    if issues:
        return {"bucket": bucket_name, "issues": issues, "pab": pab}
    return None


def scan_all_buckets():
    findings = []
    for bucket in s3.list_buckets()["Buckets"]:
        try:
            finding = evaluate_bucket(bucket["Name"])
            if finding:
                findings.append(finding)
        except ClientError as e:
            findings.append({"bucket": bucket["Name"], "issues": [f"could not evaluate: {e}"], "pab": None})
    return findings


def build_slack_message(findings, mode, event_detail=None):
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"*S3 Public Access Block Drift Check* ({mode}) — {now_str}"]

    if event_detail:
        lines.append(
            f"Triggered by `{event_detail.get('eventName')}` on bucket "
            f"`{event_detail.get('bucket', 'unknown')}` by `{event_detail.get('userIdentity', 'unknown')}`"
        )

    if not findings:
        lines.append(":white_check_mark: No public-access drift detected.")
        return "\n".join(lines)

    lines.append(f":rotating_light: {len(findings)} bucket(s) with public-access drift:")
    for f in findings:
        lines.append(f"  - `{f['bucket']}`: {'; '.join(f['issues'])}")

    return "\n".join(lines)


def post_to_slack(message):
    payload = json.dumps({"text": message}).encode("utf-8")
    req = urllib.request.Request(
        SLACK_WEBHOOK_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"Slack post failed with status {resp.status}")


def extract_bucket_from_cloudtrail_event(detail):
    """Pull the bucket name out of a CloudTrail S3 event's requestParameters."""
    params = detail.get("requestParameters", {}) or {}
    return params.get("bucketName")


def lambda_handler(event, context):
    detail = event.get("detail")

    if detail and detail.get("eventSource") == "s3.amazonaws.com":
        # Real-time path: a specific bucket changed, check just that one
        bucket_name = extract_bucket_from_cloudtrail_event(detail)
        mode = "real-time"
        event_summary = {
            "eventName": detail.get("eventName"),
            "bucket": bucket_name,
            "userIdentity": (detail.get("userIdentity") or {}).get("arn", "unknown"),
        }
        findings = []
        if bucket_name:
            finding = evaluate_bucket(bucket_name)
            if finding:
                findings.append(finding)
        if findings:
            post_to_slack(build_slack_message(findings, mode, event_summary))
    else:
        # Scheduled sweep path: check every bucket in the account
        mode = "scheduled sweep"
        findings = scan_all_buckets()
        post_to_slack(build_slack_message(findings, mode))

    result = {"mode": mode, "flagged_count": len(findings), "findings": findings}
    print(json.dumps(result, default=str))
    return result
