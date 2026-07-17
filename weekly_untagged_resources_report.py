"""
Weekly Untagged AWS Resource Report - AWS Lambda

Scans resources across AWS services using the Resource Groups Tagging
API (one call covers EC2, EBS, S3, RDS, Lambda, ELB/ALB, and more) and
flags any resource missing one or more required tags. Posts a summary
to Slack via Incoming Webhook.

Schedule with an EventBridge cron rule, e.g. every Monday 8:00 AM IST
(= 2:30 AM UTC):
  cron(30 2 ? * MON *)

Environment variables:
  REQUIRED_TAGS       Comma-separated list of tag keys every resource
                       must have (default: "Owner,Environment")
  SLACK_WEBHOOK_URL    Slack Incoming Webhook URL (required)
  RESOURCE_TYPE_FILTERS  Optional comma-separated list of resource type
                          filters to narrow the scan, e.g.
                          "ec2:instance,ec2:volume,s3,rds:db,lambda:function"
                          (default: scan all resource types)
  REGIONS              Optional comma-separated list of regions to scan
                        (default: current Lambda region only — the
                        Tagging API is regional, so multi-region needs
                        one call per region)

IAM permissions needed:
  tag:GetResources, sns:Publish (if using SNS instead of Slack)
"""

import os
import json
import urllib.request
from datetime import datetime, timezone

import boto3

REQUIRED_TAGS = [t.strip() for t in os.environ.get("REQUIRED_TAGS", "Owner,Environment").split(",") if t.strip()]
SLACK_WEBHOOK_URL = os.environ["SLACK_WEBHOOK_URL"]
RESOURCE_TYPE_FILTERS = [t.strip() for t in os.environ.get("RESOURCE_TYPE_FILTERS", "").split(",") if t.strip()]
REGIONS_ENV = os.environ.get("REGIONS", "")


def get_regions():
    if REGIONS_ENV.strip():
        return [r.strip() for r in REGIONS_ENV.split(",") if r.strip()]
    return [boto3.session.Session().region_name]


def scan_region(region):
    client = boto3.client("resourcegroupstaggingapi", region_name=region)
    paginator = client.get_paginator("get_resources")

    kwargs = {"ResourcesPerPage": 100}
    if RESOURCE_TYPE_FILTERS:
        kwargs["ResourceTypeFilters"] = RESOURCE_TYPE_FILTERS

    findings = []
    for page in paginator.paginate(**kwargs):
        for resource in page["ResourceTagMappingList"]:
            arn = resource["ResourceARN"]
            tags = {t["Key"] for t in resource.get("Tags", [])}
            missing = [t for t in REQUIRED_TAGS if t not in tags]
            if missing:
                findings.append({"region": region, "arn": arn, "missing_tags": missing})
    return findings


def build_slack_message(all_findings, regions_scanned):
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"*Weekly Untagged Resource Report*  ({now_str})"]
    lines.append(f"Regions scanned: {', '.join(regions_scanned)} | Required tags: {', '.join(REQUIRED_TAGS)}")

    if not all_findings:
        lines.append(":white_check_mark: No resources missing required tags.")
        return "\n".join(lines)

    lines.append(f":warning: {len(all_findings)} resource(s) missing required tags:")

    # Group by resource type (parsed out of the ARN) for readability
    by_type = {}
    for f in all_findings:
        parts = f["arn"].split(":")
        rtype = parts[2] + (":" + parts[5].split("/")[0] if len(parts) > 5 and "/" in parts[5] else "")
        by_type.setdefault(rtype, []).append(f)

    max_lines_per_type = 15
    for rtype, items in sorted(by_type.items()):
        lines.append(f"\n*{rtype}* ({len(items)})")
        for f in items[:max_lines_per_type]:
            lines.append(f"  - `{f['arn']}` missing: {', '.join(f['missing_tags'])}")
        if len(items) > max_lines_per_type:
            lines.append(f"  ...and {len(items) - max_lines_per_type} more")

    return "\n".join(lines)


def post_to_slack(message):
    # Slack has a ~40k char hard limit per message; chunk defensively at 3800
    # to stay well within typical block/text limits.
    chunk_size = 3800
    chunks = [message[i:i + chunk_size] for i in range(0, len(message), chunk_size)] or [message]
    for chunk in chunks:
        payload = json.dumps({"text": chunk}).encode("utf-8")
        req = urllib.request.Request(
            SLACK_WEBHOOK_URL, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"Slack post failed with status {resp.status}")


def lambda_handler(event, context):
    regions = get_regions()
    all_findings = []
    for region in regions:
        all_findings.extend(scan_region(region))

    message = build_slack_message(all_findings, regions)
    post_to_slack(message)

    result = {
        "regions_scanned": regions,
        "required_tags": REQUIRED_TAGS,
        "flagged_count": len(all_findings),
        "findings": all_findings,
    }
    print(json.dumps(result, default=str))
    return result
