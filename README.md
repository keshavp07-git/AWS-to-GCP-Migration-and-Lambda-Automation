# AWS Lambda Automation Scripts

A set of serverless automation scripts for cost control, security, and operational
health checks across AWS. Each script is a standalone Lambda function, configured
via environment variables and triggered by EventBridge (schedule or event pattern).

| Script | Purpose | Trigger |
|---|---|---|
| `stale_ec2_detector.py` | Flags idle/forgotten EC2 instances | Scheduled |
| `eks_health_slack_notifier.py` | Checks EKS nodegroup + node health, posts to Slack | Scheduled (8:00 AM) |
| `weekly_untagged_resources_report.py` | Finds resources missing required tags | Scheduled (weekly) |
| `s3_pab_drift_detector.py` | Alerts if S3 public-access protections are weakened | Real-time (CloudTrail) + scheduled sweep |

---

## Architecture Overview

![AWS Lambda Automation Flow Diagram](./Flow_Diagram.png)

---

## 1. `stale_ec2_detector.py`

Flags EC2 instances that look abandoned, using two signals: low average CPU
over a lookback window (CloudWatch) and instance age past a minimum threshold.
Can optionally auto-stop matched instances.

**Environment variables**
| Variable | Default | Description |
|---|---|---|
| `CPU_THRESHOLD_PERCENT` | `5` | Avg CPU % below which an instance is "idle" |
| `LOOKBACK_DAYS` | `14` | CloudWatch lookback window |
| `MIN_AGE_DAYS` | `7` | Minimum running age before an instance is considered |
| `EXEMPT_TAG_KEY` / `EXEMPT_TAG_VALUE` | `KeepAlive` / `true` | Tag that exempts an instance |
| `SNS_TOPIC_ARN` | — | SNS topic to publish the report to |
| `AUTO_STOP` | `false` | Set `true` to actually stop stale instances (dry-run otherwise) |
| `REGIONS` | current region | Comma-separated regions to scan |

**IAM:** `ec2:DescribeInstances`, `ec2:StopInstances`, `cloudwatch:GetMetricStatistics`, `sns:Publish`

**Schedule:** any interval, e.g. daily or weekly cron.

---

## 2. `eks_health_slack_notifier.py`

Checks EKS health at two levels — nodegroup status via the EKS API (AWS-side),
and actual node `Ready` condition via the Kubernetes API (cluster-side),
authenticated with an STS-derived bearer token (no `aws-cli` binary needed).
Posts a summary to Slack.

**Environment variables**
| Variable | Default | Description |
|---|---|---|
| `EKS_CLUSTER_NAME` | — (required) | Cluster to check |
| `SLACK_WEBHOOK_URL` | — (required) | Slack Incoming Webhook |
| `AWS_REGION` | Lambda's region | Region of the cluster |
| `SKIP_K8S_CHECK` | `false` | Set `true` to skip the K8s-side check (avoids needing extra deps) |

**IAM:** `eks:DescribeCluster`, `eks:DescribeNodegroup`, `eks:ListNodegroups`, `sts:GetCallerIdentity`.
The Lambda execution role must also be mapped into the cluster's `aws-auth` ConfigMap
(or EKS access entries) for the Kubernetes-side check.

**Packaging:** the K8s-side check needs the `kubernetes` and `requests` pip packages,
which aren't in the default Lambda runtime — bundle as a layer, or set
`SKIP_K8S_CHECK=true` to run with zero extra dependencies.

**Schedule (8:00 AM IST → UTC):**
```
cron(30 2 * * ? *)
```

---

## 3. `weekly_untagged_resources_report.py`

Scans resources across services (EC2, EBS, S3, RDS, Lambda, ELB, etc.) using the
Resource Groups Tagging API in a single call, and flags anything missing required
tags. Posts a grouped summary to Slack.

**Environment variables**
| Variable | Default | Description |
|---|---|---|
| `REQUIRED_TAGS` | `Owner,Environment` | Comma-separated required tag keys |
| `SLACK_WEBHOOK_URL` | — (required) | Slack Incoming Webhook |
| `RESOURCE_TYPE_FILTERS` | all types | Comma-separated resource type filters to narrow the scan |
| `REGIONS` | current region | Comma-separated regions to scan |

**IAM:** `tag:GetResources`

**Schedule (weekly, Monday 8:00 AM IST → UTC):**
```
cron(30 2 ? * MON *)
```

---

## 4. `s3_pab_drift_detector.py`

Alerts when an S3 bucket's Public Access Block gets weakened/removed, or when a
bucket policy/ACL grants public access. Runs in two modes from the same handler:

- **Real-time:** triggered by an EventBridge rule matching CloudTrail events
  (`PutBucketPublicAccessBlock`, `DeleteBucketPublicAccessBlock`, `PutBucketPolicy`,
  `PutBucketAcl`) — checks just the affected bucket within seconds of the change.
  Requires an existing CloudTrail trail logging S3 management events.
- **Scheduled sweep:** a plain cron trigger (no event detail) runs a full-account
  scan as a safety net for anything the real-time path missed.

**Environment variables**
| Variable | Default | Description |
|---|---|---|
| `SLACK_WEBHOOK_URL` | — (required) | Slack Incoming Webhook |
| `EXPECT_FULL_BLOCK` | `true` | Require all 4 PAB settings enabled as the secure baseline |

**IAM:** `s3:GetBucketPublicAccessBlock`, `s3:GetBucketPolicyStatus`, `s3:ListAllMyBuckets`, `s3:GetBucketLocation`

**EventBridge event pattern (real-time mode):**
```json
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
```

**Scheduled sweep (weekly, Monday 8:00 AM IST → UTC):**
```
cron(30 2 ? * MON *)
```

---

## Common setup notes

- All scripts print a JSON result to CloudWatch Logs in addition to any
  Slack/SNS notification, so logs stay queryable even if a notification fails.
- Slack-based scripts expect an [Incoming Webhook URL](https://api.slack.com/messaging/webhooks)
  stored in `SLACK_WEBHOOK_URL` — store it in Secrets Manager or SSM Parameter
  Store (SecureString) rather than plaintext in the Lambda console if this goes
  into a real environment.
- Runtime: Python 3.12+, using `boto3` (included in the Lambda runtime) except
  where noted (`eks_health_slack_notifier.py` needs extra packages for the
  Kubernetes-side check).
