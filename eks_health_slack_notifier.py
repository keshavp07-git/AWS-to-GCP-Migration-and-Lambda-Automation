"""
EKS Node Health Check + Slack Notifier - AWS Lambda

Checks an EKS cluster's node health at two levels and posts a summary
report to a Slack channel via Incoming Webhook:

  1. AWS-side: nodegroup status/health via the EKS API (boto3)
  2. Kubernetes-side: actual node "Ready" condition via the K8s API,
     authenticated using an EKS bearer token derived from STS (no
     aws-cli / aws-iam-authenticator binary needed)

Schedule this with an EventBridge cron rule for 8:00 AM in your
timezone, e.g. for IST (UTC+5:30) run at 2:30 AM UTC:
  cron(30 2 * * ? *)

Environment variables:
  EKS_CLUSTER_NAME     Name of the EKS cluster to check (required)
  SLACK_WEBHOOK_URL    Slack Incoming Webhook URL (required)
  AWS_REGION           Region of the cluster (defaults to Lambda's region)

IAM permissions needed:
  eks:DescribeCluster, eks:DescribeNodegroup, eks:ListNodegroups,
  sts:GetCallerIdentity
  Plus: the Lambda's execution role must be mapped in the cluster's
  aws-auth ConfigMap (or EKS access entries) with at least read access
  (e.g. view/get/list on nodes) for the Kubernetes-side check to work.

Packaging note:
  The Kubernetes-side check needs the `kubernetes` and `requests`
  pip packages, which aren't in the default Lambda runtime. Either:
    - Build a Lambda layer with: pip install kubernetes requests -t python/
    - Or package this file with dependencies via SAM/Docker build
  If you'd rather avoid extra dependencies, set SKIP_K8S_CHECK=true
  and this will only report AWS-side nodegroup health.
"""

import os
import json
import base64
import urllib.request
from datetime import datetime, timezone

import boto3
import botocore.session
from botocore.signers import RequestSigner

CLUSTER_NAME = os.environ["EKS_CLUSTER_NAME"]
SLACK_WEBHOOK_URL = os.environ["SLACK_WEBHOOK_URL"]
REGION = os.environ.get("AWS_REGION") or boto3.session.Session().region_name
SKIP_K8S_CHECK = os.environ.get("SKIP_K8S_CHECK", "false").lower() == "true"

STS_TOKEN_EXPIRES_IN = 60


def get_bearer_token(cluster_name, region):
    """Build an EKS-compatible bearer token from STS, without needing
    aws-cli or aws-iam-authenticator installed."""
    session = botocore.session.get_session()
    client = session.create_client("sts", region_name=region)
    service_id = client.meta.service_model.service_id

    signer = RequestSigner(
        service_id,
        region,
        "sts",
        "v4",
        session.get_credentials(),
        session.get_component("event_emitter"),
    )

    params = {
        "method": "GET",
        "url": f"https://sts.{region}.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15",
        "body": {},
        "headers": {"x-k8s-aws-id": cluster_name},
        "context": {},
    }

    signed_url = signer.generate_presigned_url(
        params, region_name=region, expires_in=STS_TOKEN_EXPIRES_IN, operation_name=""
    )
    token = "k8s-aws-v1." + base64.urlsafe_b64encode(signed_url.encode("utf-8")).decode("utf-8").rstrip("=")
    return token


def check_nodegroups_aws_side(eks_client, cluster_name):
    nodegroup_names = eks_client.list_nodegroups(clusterName=cluster_name)["nodegroups"]
    results = []
    for ng_name in nodegroup_names:
        ng = eks_client.describe_nodegroup(clusterName=cluster_name, nodegroupName=ng_name)["nodegroup"]
        scaling = ng.get("scalingConfig", {})
        results.append(
            {
                "name": ng_name,
                "status": ng["status"],
                "health_issues": ng.get("health", {}).get("issues", []),
                "desired_size": scaling.get("desiredSize"),
                "min_size": scaling.get("minSize"),
                "max_size": scaling.get("maxSize"),
            }
        )
    return results


def check_nodes_k8s_side(cluster_name, region):
    from kubernetes import client as k8s_client

    eks = boto3.client("eks", region_name=region)
    cluster = eks.describe_cluster(name=cluster_name)["cluster"]
    endpoint = cluster["endpoint"]
    ca_data = cluster["certificateAuthority"]["data"]

    token = get_bearer_token(cluster_name, region)

    ca_path = "/tmp/eks_ca.crt"
    with open(ca_path, "wb") as f:
        f.write(base64.b64decode(ca_data))

    configuration = k8s_client.Configuration()
    configuration.host = endpoint
    configuration.ssl_ca_cert = ca_path
    configuration.api_key = {"authorization": f"Bearer {token}"}

    api = k8s_client.CoreV1Api(k8s_client.ApiClient(configuration))
    nodes = api.list_node().items

    node_report = []
    for node in nodes:
        conditions = {c.type: c.status for c in node.status.conditions}
        ready = conditions.get("Ready") == "True"
        node_report.append(
            {
                "name": node.metadata.name,
                "ready": ready,
                "conditions": conditions,
            }
        )
    return node_report


def build_slack_message(cluster_name, nodegroup_results, node_results, error=None):
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    header = f"*EKS Health Check — `{cluster_name}`*  ({now_str})"
    lines = [header]

    if error:
        lines.append(f":red_circle: Check failed: {error}")
        return "\n".join(lines)

    unhealthy_ngs = [ng for ng in nodegroup_results if ng["status"] != "ACTIVE" or ng["health_issues"]]
    if unhealthy_ngs:
        lines.append(f":warning: {len(unhealthy_ngs)} nodegroup(s) with issues:")
        for ng in unhealthy_ngs:
            issues = ", ".join(i.get("message", str(i)) for i in ng["health_issues"]) or "not ACTIVE"
            lines.append(f"  - `{ng['name']}` status={ng['status']} issues={issues}")
    else:
        lines.append(f":white_check_mark: All {len(nodegroup_results)} nodegroup(s) ACTIVE, no health issues")

    for ng in nodegroup_results:
        lines.append(f"  - `{ng['name']}` desired={ng['desired_size']} min={ng['min_size']} max={ng['max_size']}")

    if node_results is not None:
        not_ready = [n for n in node_results if not n["ready"]]
        if not_ready:
            lines.append(f":warning: {len(not_ready)} of {len(node_results)} node(s) NOT Ready:")
            for n in not_ready:
                lines.append(f"  - `{n['name']}`")
        else:
            lines.append(f":white_check_mark: All {len(node_results)} node(s) Ready")
    else:
        lines.append(":information_source: Kubernetes-side node check skipped (SKIP_K8S_CHECK=true)")

    return "\n".join(lines)


def post_to_slack(message):
    payload = json.dumps({"text": message}).encode("utf-8")
    req = urllib.request.Request(
        SLACK_WEBHOOK_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req) as resp:
        return resp.status


def lambda_handler(event, context):
    eks_client = boto3.client("eks", region_name=REGION)

    try:
        nodegroup_results = check_nodegroups_aws_side(eks_client, CLUSTER_NAME)
        node_results = None if SKIP_K8S_CHECK else check_nodes_k8s_side(CLUSTER_NAME, REGION)
        message = build_slack_message(CLUSTER_NAME, nodegroup_results, node_results)
        status = "ok"
    except Exception as e:
        message = build_slack_message(CLUSTER_NAME, [], None, error=str(e))
        nodegroup_results, node_results = [], None
        status = "error"

    post_to_slack(message)

    result = {
        "status": status,
        "cluster": CLUSTER_NAME,
        "nodegroups": nodegroup_results,
        "nodes": node_results,
    }
    print(json.dumps(result, default=str))
    return result
