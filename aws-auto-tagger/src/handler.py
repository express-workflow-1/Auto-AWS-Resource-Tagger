"""Tag newly created AWS resources from CloudTrail events delivered through SQS."""
import json
import logging
import os
import re

import boto3

log = logging.getLogger()
log.setLevel(logging.INFO)

ROLE_NAME = os.environ.get("TAGGING_ROLE_NAME", "auto-tagger-tagging-role")
STATIC_TAGS = json.loads(os.environ.get("STATIC_TAGS", "{}"))
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"
TOPIC_ARN = os.environ.get("NOTIFY_TOPIC_ARN", "")

# (eventSource prefix, eventName) -> (response key holding the resource ID)
EC2 = {
    "CreateVolume": "volumeId",
    "CreateSnapshot": "snapshotId",
    "CreateImage": "imageId",
    "CreateVpc": "vpcId",
    "CreateSubnet": "subnetId",
    "CreateSecurityGroup": "groupId",
    "CreateInternetGateway": "internetGatewayId",
    "CreateNatGateway": "natGatewayId",
    "CreateRouteTable": "routeTableId",
    "AllocateAddress": "allocationId",
}


def find(obj, key):
    """Return the first value stored under key anywhere in a nested structure."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        obj = list(obj.values())
    if isinstance(obj, list):
        for item in obj:
            found = find(item, key)
            if found is not None:
                return found
    return None


def _arn(service, d, resource):
    return f"arn:aws:{service}:{d['awsRegion']}:{d['recipientAccountId']}:{resource}"


def _queue_arn(d):
    account, name = d["responseElements"]["queueUrl"].rstrip("/").split("/")[-2:]
    return f"arn:aws:sqs:{d['awsRegion']}:{account}:{name}"


# Each extractor returns a list of ARNs. Add a service by adding a line here,
# then add its event name to spoke.yaml and its tag permission to the role.
ARNS = {
    ("s3", "CreateBucket"): lambda d: [f"arn:aws:s3:::{d['requestParameters']['bucketName']}"],
    ("lambda", "CreateFunction20150331"): lambda d: [d["responseElements"]["functionArn"]],
    ("dynamodb", "CreateTable"): lambda d: [d["responseElements"]["tableDescription"]["tableArn"]],
    ("rds", "CreateDBInstance"): lambda d: [d["responseElements"]["dBInstanceArn"]],
    ("rds", "CreateDBCluster"): lambda d: [d["responseElements"]["dBClusterArn"]],
    ("sqs", "CreateQueue"): lambda d: [_queue_arn(d)],
    ("sns", "CreateTopic"): lambda d: [d["responseElements"]["topicArn"]],
    ("ecs", "CreateCluster"): lambda d: [d["responseElements"]["cluster"]["clusterArn"]],
    ("ecr", "CreateRepository"): lambda d: [d["responseElements"]["repository"]["repositoryArn"]],
    ("eks", "CreateCluster"): lambda d: [d["responseElements"]["cluster"]["arn"]],
    ("elasticloadbalancing", "CreateLoadBalancer"):
        lambda d: [x["loadBalancerArn"] for x in d["responseElements"].get("loadBalancers", [])],
    ("elasticloadbalancing", "CreateTargetGroup"):
        lambda d: [x["targetGroupArn"] for x in d["responseElements"].get("targetGroups", [])],
    ("logs", "CreateLogGroup"):
        lambda d: [_arn("logs", d, f"log-group:{d['requestParameters']['logGroupName']}")],
    ("secretsmanager", "CreateSecret"): lambda d: [d["responseElements"]["aRN"]],
    ("kms", "CreateKey"): lambda d: [d["responseElements"]["keyMetadata"]["arn"]],
    ("elasticfilesystem", "CreateFileSystem"):
        lambda d: [_arn("elasticfilesystem", d, f"file-system/{d['responseElements']['fileSystemId']}")],
}


def build_tags(d):
    who = d.get("userIdentity", {})
    tags = dict(STATIC_TAGS)
    tags["CreatedBy"] = who.get("arn") or who.get("invokedBy") or who.get("principalId", "unknown")
    tags["CreatedOn"] = d["eventTime"]
    return {k: re.sub(r"[^\w .:/=+\-@]", "_", str(v))[:256] for k, v in tags.items()}


def session(account, region):
    creds = boto3.client("sts").assume_role(
        RoleArn=f"arn:aws:iam::{account}:role/{ROLE_NAME}",
        RoleSessionName="auto-tagger",
    )["Credentials"]
    return boto3.session.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=region,
    )


def missing(tags, existing):
    """Never overwrite a tag someone already set."""
    return {k: v for k, v in tags.items() if k not in existing}


def tag_ec2(sess, ids, tags):
    ec2 = sess.client("ec2")
    changed = []
    for rid in ids:
        found = ec2.describe_tags(Filters=[{"Name": "resource-id", "Values": [rid]}])["Tags"]
        new = missing(tags, {t["Key"] for t in found})
        if new:
            ec2.create_tags(Resources=[rid], Tags=[{"Key": k, "Value": v} for k, v in new.items()])
            changed.append(rid)
    return changed


def launched_ids(sess, d):
    """Instances plus the volumes and network interfaces created with them."""
    ids = [i["instanceId"] for i in d["responseElements"]["instancesSet"]["items"]]
    for res in sess.client("ec2").describe_instances(InstanceIds=ids)["Reservations"]:
        for inst in res["Instances"]:
            volumes = [m["Ebs"]["VolumeId"] for m in inst.get("BlockDeviceMappings", []) if "Ebs" in m]
            if inst.get("RootDeviceType") == "ebs" and not volumes:
                raise RuntimeError("volumes not attached yet, retrying")
            ids += volumes + [n["NetworkInterfaceId"] for n in inst.get("NetworkInterfaces", [])]
    return ids


def tag_iam(sess, d, tags):
    iam = sess.client("iam")
    kind = "Role" if d["eventName"] == "CreateRole" else "User"
    name = {f"{kind}Name": d["requestParameters"][f"{kind.lower()}Name"]}
    existing = getattr(iam, f"list_{kind.lower()}_tags")(**name)["Tags"]
    new = missing(tags, {t["Key"] for t in existing})
    if new:
        getattr(iam, f"tag_{kind.lower()}")(**name, Tags=[{"Key": k, "Value": v} for k, v in new.items()])
        return [name[f"{kind}Name"]]
    return []


def tag_arns(sess, arns, tags):
    api = sess.client("resourcegroupstaggingapi")
    changed = []
    for arn in arns:
        current = api.get_resources(ResourceARNList=[arn])["ResourceTagMappingList"]
        existing = {t["Key"] for r in current for t in r["Tags"]}
        new = missing(tags, existing)
        if new:
            failed = api.tag_resources(ResourceARNList=[arn], Tags=new).get("FailedResourcesMap")
            if failed:
                raise RuntimeError(f"tagging failed: {failed}")
            changed.append(arn)
    return changed


def summary(d, resources, tags, prefix=""):
    return (f"{prefix}{d['eventName']} in {d['recipientAccountId']} / {d['awsRegion']}\n"
            f"  Created by: {tags['CreatedBy']}\n"
            f"  Resources: {', '.join(resources)}")


def notify(lines):
    """Send one digest per batch. A failed email must not fail the tagging."""
    if not (TOPIC_ARN and lines):
        return
    body = "\n\n".join(lines)
    try:
        boto3.client("sns").publish(
            TopicArn=TOPIC_ARN,
            Subject=f"Auto-tagger: {len(lines)} creation event(s)",
            Message=body[:60000],
        )
    except Exception:
        log.exception("notification failed")


def process(event):
    d = event["detail"]
    if d.get("errorCode"):
        return
    service, name = d["eventSource"].split(".")[0], d["eventName"]
    supported = (service, name) in ARNS or (service == "ec2" and (name in EC2 or name == "RunInstances")) \
        or (service == "iam" and name in ("CreateRole", "CreateUser"))
    if not supported:
        log.warning("unsupported event %s:%s", service, name)
        return

    account, region = d["recipientAccountId"], d["awsRegion"]
    tags = build_tags(d)
    log.info(json.dumps({"account": account, "region": region, "event": name,
                         "tags": tags, "dryRun": DRY_RUN}))
    if DRY_RUN:
        return summary(d, ["(not tagged)"], tags, "[DRY RUN] ")

    sess = session(account, region)
    if service == "ec2":
        if name == "RunInstances":
            ids = launched_ids(sess, d)
        else:
            ids = [find(d["responseElements"], EC2[name])]
        changed = tag_ec2(sess, [i for i in ids if i], tags)
    elif service == "iam":
        changed = tag_iam(sess, d, tags)
    else:
        changed = tag_arns(sess, ARNS[(service, name)](d), tags)
    return summary(d, changed, tags) if changed else None


def handler(event, _context):
    failures, lines = [], []
    for record in event["Records"]:
        try:
            line = process(json.loads(record["body"]))
            if line:
                lines.append(line)
        except Exception:
            log.exception("failed message %s", record["messageId"])
            failures.append({"itemIdentifier": record["messageId"]})
    notify(lines)
    return {"batchItemFailures": failures}
