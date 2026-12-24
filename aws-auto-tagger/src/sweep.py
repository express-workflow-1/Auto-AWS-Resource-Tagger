"""Report resources that are missing the marker tag. Read-only: it tags nothing."""
import collections
import csv
import io
import logging
import os
from datetime import datetime, timezone

import boto3

from handler import session

log = logging.getLogger()
log.setLevel(logging.INFO)


def untagged(sess, key):
    """Yield resources that support tags but lack the key."""
    pages = sess.client("resource-explorer-2").get_paginator("list_resources").paginate(
        Filters={"FilterString": f"resourcetype.supports:tags -tag.key:{key}"})
    for page in pages:
        yield from page["Resources"]


def handler(_event, context):
    key = os.environ["SWEEP_TAG_KEY"]
    rows, errors = [], []
    counts = collections.Counter()
    for account in os.environ["ACCOUNT_IDS"].split(","):
        for region in os.environ["REGIONS"].split(","):
            account, region = account.strip(), region.strip()
            if context.get_remaining_time_in_millis() < 60_000:
                errors.append(f"{account}/{region}: skipped, out of time")
                continue
            try:
                for r in untagged(session(account, region), key):
                    rows.append([account, region, r["ResourceType"], r["Arn"]])
                    counts[r["ResourceType"]] += 1
            except Exception as exc:
                log.exception("sweep failed for %s/%s", account, region)
                errors.append(f"{account}/{region}: {type(exc).__name__}")

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["account", "region", "resource_type", "arn"])
    writer.writerows(rows)
    bucket = os.environ["REPORT_BUCKET"]
    name = f"untagged/{datetime.now(timezone.utc):%Y-%m-%dT%H%M%SZ}.csv"
    boto3.client("s3").put_object(Bucket=bucket, Key=name, Body=out.getvalue().encode())

    lines = [f"{len(rows)} resources are missing the '{key}' tag.", f"Report: s3://{bucket}/{name}", ""]
    lines += [f"{n:>6}  {kind}" for kind, n in counts.most_common(20)]
    if errors:
        lines += ["", f"INCOMPLETE: {len(errors)} account/Region pairs not fully checked:"] + errors[:50]
    boto3.client("sns").publish(TopicArn=os.environ["REPORT_TOPIC_ARN"],
                                Subject="Auto-tagger: untagged resource report",
                                Message="\n".join(lines))
    return {"untagged": len(rows), "errors": len(errors)}
