import os
import sys
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import handler  # noqa: E402

BASE = {"eventTime": "2026-01-01T00:00:00Z", "awsRegion": "us-east-1",
        "recipientAccountId": "111122223333",
        "userIdentity": {"arn": "arn:aws:sts::111122223333:assumed-role/dev/a,b"}}


def test_tags_are_sanitised():
    assert handler.build_tags(BASE)["CreatedBy"].endswith("dev/a_b")


def test_existing_tags_are_not_overwritten():
    assert handler.missing({"a": "1", "b": "2"}, {"a"}) == {"b": "2"}


def test_queue_arn():
    d = {**BASE, "responseElements": {"queueUrl": "https://sqs.us-east-1.amazonaws.com/111122223333/q"}}
    assert handler._queue_arn(d) == "arn:aws:sqs:us-east-1:111122223333:q"


def test_nat_gateway_id_is_found_when_nested():
    assert handler.find({"CreateNatGatewayResponse": {"natGateway": {"natGatewayId": "nat-1"}}},
                        "natGatewayId") == "nat-1"


def test_s3_bucket_is_tagged(monkeypatch):
    sess, api = MagicMock(), MagicMock()
    sess.client.return_value = api
    api.get_resources.return_value = {"ResourceTagMappingList": []}
    api.tag_resources.return_value = {"FailedResourcesMap": {}}
    monkeypatch.setattr(handler, "session", lambda *_: sess)
    handler.process({"detail": {**BASE, "eventSource": "s3.amazonaws.com", "eventName": "CreateBucket",
                                "requestParameters": {"bucketName": "b"}}})
    assert api.tag_resources.call_args.kwargs["ResourceARNList"] == ["arn:aws:s3:::b"]


def test_one_digest_per_batch(monkeypatch):
    sns = MagicMock()
    monkeypatch.setattr(handler, "TOPIC_ARN", "arn:aws:sns:us-east-1:1:t")
    monkeypatch.setattr(handler.boto3, "client", lambda *_: sns)
    monkeypatch.setattr(handler, "process", lambda _: "line")
    handler.handler({"Records": [{"body": "{}", "messageId": "1"}, {"body": "{}", "messageId": "2"}]}, None)
    sns.publish.assert_called_once()


def test_notification_failure_does_not_fail_batch(monkeypatch):
    monkeypatch.setattr(handler, "TOPIC_ARN", "arn:aws:sns:us-east-1:1:t")
    monkeypatch.setattr(handler.boto3, "client", MagicMock(side_effect=RuntimeError))
    monkeypatch.setattr(handler, "process", lambda _: "line")
    out = handler.handler({"Records": [{"body": "{}", "messageId": "1"}]}, None)
    assert out == {"batchItemFailures": []}
