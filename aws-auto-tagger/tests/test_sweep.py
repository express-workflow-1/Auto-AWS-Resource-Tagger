import os
import re
import sys
from unittest.mock import MagicMock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
import handler  # noqa: E402
import sweep  # noqa: E402


def test_every_forwarded_event_is_handled():
    text = open(os.path.join(ROOT, "templates", "spoke.yaml")).read()
    forwarded = {e for block in re.findall(r"eventName: \[(.*?)\]", text) for e in block.split(", ")}
    handled = {n for _, n in handler.ARNS} | set(handler.EC2) | {"RunInstances", "CreateRole", "CreateUser"}
    assert forwarded == handled


def test_sweep_reports_and_flags_errors(monkeypatch):
    for k, v in {"ACCOUNT_IDS": "1,2", "REGIONS": "us-east-1", "SWEEP_TAG_KEY": "ManagedBy",
                 "REPORT_BUCKET": "b", "REPORT_TOPIC_ARN": "t"}.items():
        monkeypatch.setenv(k, v)
    aws, ctx = MagicMock(), MagicMock()
    ctx.get_remaining_time_in_millis.return_value = 900_000
    monkeypatch.setattr(sweep.boto3, "client", lambda *_: aws)

    def fake(_sess, _key):
        if _sess == "2":
            raise RuntimeError("no view")
        yield {"ResourceType": "sqs:queue", "Arn": "arn:x"}

    monkeypatch.setattr(sweep, "session", lambda account, _: account)
    monkeypatch.setattr(sweep, "untagged", fake)
    assert sweep.handler({}, ctx) == {"untagged": 1, "errors": 1}
    assert "INCOMPLETE" in aws.publish.call_args.kwargs["Message"]
