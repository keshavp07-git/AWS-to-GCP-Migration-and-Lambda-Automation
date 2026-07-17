"""
Stale EC2 Instance Detector - AWS Lambda

Flags EC2 instances that look "stale" using two signals:
  1. Low CPU utilization over a lookback window (CloudWatch)
  2. Instance age beyond a threshold (long-running, possibly forgotten)

Instances tagged with an exemption tag (default: "KeepAlive=true") are
skipped. Findings are published to an SNS topic. Optionally, matched
instances can be auto-stopped (dry-run by default).

Environment variables:
  CPU_THRESHOLD_PERCENT   Average CPU % below which an instance is "idle" (default: 5)
  LOOKBACK_DAYS           CloudWatch lookback window in days (default: 14)
  MIN_AGE_DAYS            Minimum running age in days before an instance is considered (default: 7)
  EXEMPT_TAG_KEY          Tag key that exempts an instance (default: "KeepAlive")
  EXEMPT_TAG_VALUE        Tag value that exempts an instance (default: "true")
  SNS_TOPIC_ARN           SNS topic ARN to publish the report to (required for notifications)
  AUTO_STOP               "true" to actually stop stale instances, else dry-run only (default: "false")
  REGIONS                 Comma-separated list of regions to scan (default: current Lambda region only)

IAM permissions needed:
  ec2:DescribeInstances, ec2:DescribeRegions, ec2:StopInstances,
  cloudwatch:GetMetricStatistics, sns:Publish
"""

import os
import json
import boto3
from datetime import datetime, timedelta, timezone

CPU_THRESHOLD_PERCENT = float(os.environ.get("CPU_THRESHOLD_PERCENT", "5"))
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "14"))
MIN_AGE_DAYS = int(os.environ.get("MIN_AGE_DAYS", "7"))
EXEMPT_TAG_KEY = os.environ.get("EXEMPT_TAG_KEY", "KeepAlive")
EXEMPT_TAG_VALUE = os.environ.get("EXEMPT_TAG_VALUE", "true")
SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN")
AUTO_STOP = os.environ.get("AUTO_STOP", "false").lower() == "true"
REGIONS_ENV = os.environ.get("REGIONS", "")


def get_regions():
    if REGIONS_ENV.strip():
        return [r.strip() for r in REGIONS_ENV.split(",") if r.strip()]
    # default: just the region the Lambda runs in
    return [boto3.session.Session().region_name]


def is_exempt(instance):
    tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
    return tags.get(EXEMPT_TAG_KEY, "").lower() == EXEMPT_TAG_VALUE.lower()


def get_name(instance):
    tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
    return tags.get("Name", instance["InstanceId"])


def get_avg_cpu(cw_client, instance_id, start, end):
    resp = cw_client.get_metric_statistics(
        Namespace="AWS/EC2",
        MetricName="CPUUtilization",
        Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
        StartTime=start,
        EndTime=end,
        Period=3600,
        Statistics=["Average"],
    )
    points = resp.get("Datapoints", [])
    if not points:
        return None  # no data — could be a brand-new or idle-since-launch instance
    return sum(p["Average"] for p in points) / len(points)


def scan_region(region, now):
    ec2 = boto3.client("ec2", region_name=region)
    cw = boto3.client("cloudwatch", region_name=region)

    findings = []
    paginator = ec2.get_paginator("describe_instances")
    for page in paginator.paginate(
        Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
    ):
        for reservation in page["Reservations"]:
            for instance in reservation["Instances"]:
                instance_id = instance["InstanceId"]

                if is_exempt(instance):
                    continue

                launch_time = instance["LaunchTime"]
                age_days = (now - launch_time).days
                if age_days < MIN_AGE_DAYS:
                    continue

                start = now - timedelta(days=LOOKBACK_DAYS)
                avg_cpu = get_avg_cpu(cw, instance_id, start, now)

                is_idle = avg_cpu is not None and avg_cpu < CPU_THRESHOLD_PERCENT
                no_data = avg_cpu is None

                if is_idle or no_data:
                    findings.append(
                        {
                            "region": region,
                            "instance_id": instance_id,
                            "name": get_name(instance),
                            "instance_type": instance["InstanceType"],
                            "launch_time": launch_time.isoformat(),
                            "age_days": age_days,
                            "avg_cpu_percent": round(avg_cpu, 2) if avg_cpu is not None else None,
                            "reason": "no_metric_data" if no_data else "low_cpu",
                        }
                    )
    return findings


def stop_instances(findings_by_region):
    stopped = []
    for region, findings in findings_by_region.items():
        if not findings:
            continue
        ec2 = boto3.client("ec2", region_name=region)
        ids = [f["instance_id"] for f in findings]
        ec2.stop_instances(InstanceIds=ids)
        stopped.extend(ids)
    return stopped


def publish_report(all_findings, stopped_ids):
    if not SNS_TOPIC_ARN:
        return
    sns = boto3.client("sns")
    lines = [f"Stale EC2 report — {len(all_findings)} instance(s) flagged\n"]
    for f in all_findings:
        cpu_str = f"{f['avg_cpu_percent']}%" if f["avg_cpu_percent"] is not None else "no data"
        lines.append(
            f"- [{f['region']}] {f['name']} ({f['instance_id']}, {f['instance_type']}) "
            f"age={f['age_days']}d avg_cpu={cpu_str} reason={f['reason']}"
        )
    if AUTO_STOP:
        lines.append(f"\nAuto-stopped: {len(stopped_ids)} instance(s) -> {stopped_ids}")
    else:
        lines.append("\nDry-run only — no instances were stopped (set AUTO_STOP=true to enable).")

    sns.publish(
        TopicArn=SNS_TOPIC_ARN,
        Subject=f"Stale EC2 Report - {len(all_findings)} flagged",
        Message="\n".join(lines),
    )


def lambda_handler(event, context):
    now = datetime.now(timezone.utc)
    findings_by_region = {}
    all_findings = []

    for region in get_regions():
        region_findings = scan_region(region, now)
        findings_by_region[region] = region_findings
        all_findings.extend(region_findings)

    stopped_ids = []
    if AUTO_STOP and all_findings:
        stopped_ids = stop_instances(findings_by_region)

    publish_report(all_findings, stopped_ids)

    result = {
        "flagged_count": len(all_findings),
        "auto_stop_enabled": AUTO_STOP,
        "stopped_instance_ids": stopped_ids,
        "findings": all_findings,
    }
    print(json.dumps(result, default=str))
    return result
