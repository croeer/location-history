import base64
import hashlib
import json
import os
import secrets
import unittest
from unittest.mock import patch

from src import ingest


class ClientError(Exception):
    pass


class Errors:
    ClientError = ClientError

    class ConditionalCheckFailedException(ClientError):
        pass


class MemoryDynamo:
    exceptions = Errors

    def __init__(self):
        self.items = {}

    def put_item(self, *, TableName, Item, ConditionExpression):
        assert TableName == "test-table"
        assert ConditionExpression == "attribute_not_exists(device_id)"
        key = (Item["device_id"]["S"], Item["timestamp"]["S"])
        if key in self.items:
            raise Errors.ConditionalCheckFailedException()
        self.items[key] = Item


class IngestTest(unittest.TestCase):
    def setUp(self):
        token = "lh_" + secrets.token_hex(32)
        self.headers = {"authorization": "Bearer " + token, "content-type": "application/json"}
        env = {"TABLE_NAME": "test-table", "TOKEN_SHA256": hashlib.sha256(token.encode()).hexdigest()}
        self.enterContext(patch.dict(os.environ, env))
        self.db = MemoryDynamo()
        self.client = self.enterContext(patch.object(ingest, "database", return_value=self.db))
        self.point = dict(device_id="simulator", timestamp="2015-03-01T00:15:00+01:00",
                          latitude=0.0123, longitude=-0.0456, accuracy=0, zone="not_home")

    def send(self, **fields):
        return ingest.handler({"headers": self.headers, "body": json.dumps(self.point | fields)}, None)["statusCode"]

    def test_import_and_duplicate(self):
        self.assertEqual(self.send(), 204)
        self.assertEqual(self.send(), 204)
        self.assertEqual(self.send(timestamp="2015-02-28T23:15:00.000000Z", latitude=80), 204)
        item = self.db.items["simulator", "2015-02-28T23:15:00.000000Z"]
        self.assertEqual(item["latitude"], {"N": "0.0123"})
        self.assertEqual(item["longitude"], {"N": "-0.0456"})
        self.assertEqual(item["accuracy"], {"N": "0"})
        self.assertEqual(item["zone"], {"S": "not_home"})
        self.assertEqual(len(self.db.items), 1)
        self.assertEqual(self.send(timestamp="2015-02-28T23:15:00.000001Z"), 204)
        self.assertEqual(self.send(device_id="simulator-2"), 204)
        self.assertEqual(len(self.db.items), 3)

    def test_boundaries(self):
        for lat, lon in [(-90, -180), (90, 180)]:
            self.assertEqual(self.send(latitude=lat, longitude=lon), 204)

    def test_auth_before_database(self):
        for header in ["", "Basic abc", "Bearer lh_" + "0" * 64, os.environ["TOKEN_SHA256"]]:
            self.headers["authorization"] = header
            self.assertEqual(self.send(), 401)
        self.client.assert_not_called()

    def test_invalid_fields(self):
        for fields in [dict(latitude=True), dict(latitude=90.01), dict(longitude=-181),
                       dict(longitude="1"), dict(accuracy=-1), dict(latitude=None),
                       dict(accuracy=float("nan")), dict(latitude=1e-160), dict(zone=[]),
                       dict(zone=""), dict(device_id="a/b"), dict(extra="x"),
                       dict(timestamp="2015-02-30T00:00:00Z"),
                       dict(timestamp="2015-01-01T01:00:00"),
                       dict(timestamp="2015-01-01T01:00:00.1234567Z")]:
            with self.subTest(fields=fields):
                self.assertEqual(self.send(**fields), 400)
        self.client.assert_not_called()

    def test_malformed_bodies(self):
        for body in ["{", "[]", "{}", '{"zone":"x","zone":"y"}', " " * 4097, None]:
            result = ingest.handler({"headers": self.headers, "body": body}, None)
            self.assertEqual(result["statusCode"], 400)
        self.client.assert_not_called()

    def test_encoded_body(self):
        body = base64.b64encode(json.dumps(self.point).encode()).decode()
        event = {"headers": self.headers, "isBase64Encoded": True, "body": body}
        self.assertEqual(ingest.handler(event, None)["statusCode"], 204)
        self.assertEqual(ingest.handler(event | {"body": "%%%"}, None)["statusCode"], 400)

    def test_content_type(self):
        self.headers["content-type"] = "text/plain"
        self.assertEqual(self.send(), 415)
        self.client.assert_not_called()

    def test_write_failure_allows_retry(self):
        with patch.object(self.db, "put_item", side_effect=ClientError(str(self.point))):
            with self.assertLogs(level="WARNING") as logs:
                self.assertEqual(self.send(), 503)
        self.assertEqual([r.getMessage() for r in logs.records], ["Location ingestion returned HTTP 503"])
        self.assertEqual(self.send(), 204)

    def test_unexpected_error_is_sanitized_for_lambda_runtime(self):
        import traceback
        with patch.object(self.db, "put_item", side_effect=RuntimeError(str(self.point))):
            try:
                self.send()
            except RuntimeError as error:
                self.assertEqual(str(error), "Location ingestion failed")
                self.assertNotIn(str(self.point), traceback.format_exc())
            else:
                self.fail("Lambda should report the failed invocation")
