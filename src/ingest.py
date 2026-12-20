"""Receive API Gateway HTTP API v2 requests. Never log event data."""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache

DEVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
FIELDS = {"device_id", "timestamp", "latitude", "longitude", "accuracy", "zone"}


def authorized(header):
    match = re.fullmatch(r"Bearer (lh_[0-9a-f]{64})", header, re.ASCII | re.IGNORECASE)
    if not match:
        return False
    digest = hashlib.sha256(match[1].encode("ascii")).hexdigest()
    return hmac.compare_digest(digest, os.environ["TOKEN_SHA256"])


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def numeric(value, lower, upper=None):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("expected finite number")
    if value < lower or (upper is not None and value > upper):
        raise ValueError("out of range")
    if not value:
        return {"N": "0"}
    if len(value.as_tuple().digits) > 38 or not -130 <= value.adjusted() <= 125:
        raise ValueError("unsupported precision")
    return {"N": str(value)}


def item_from(event):
    body = event["body"]
    if not isinstance(body, str) or len(body) > 8192:
        raise ValueError("invalid body")
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body, validate=True).decode("utf-8")
    if len(body.encode("utf-8")) > 4096:
        raise ValueError("oversized")
    data = json.loads(body, parse_float=Decimal, parse_int=Decimal,
                      object_pairs_hook=unique_fields)
    if not isinstance(data, dict) or set(data) != FIELDS:
        raise ValueError("invalid fields")
    if not DEVICE.fullmatch(data["device_id"]) or not TIME.fullmatch(data["timestamp"]):
        raise ValueError("invalid key")
    instant = datetime.fromisoformat(data["timestamp"].replace("Z", "+00:00"))
    stamp = instant.astimezone(timezone.utc).isoformat(timespec="microseconds")
    zone = data["zone"]
    if not isinstance(zone, str) or not zone.strip() or len(zone.encode()) > 256:
        raise ValueError("invalid zone")
    return {
        "device_id": {"S": data["device_id"]},
        "timestamp": {"S": stamp.replace("+00:00", "Z")},
        "latitude": numeric(data["latitude"], -90, 90),
        "longitude": numeric(data["longitude"], -180, 180),
        "accuracy": numeric(data["accuracy"], 0),
        "zone": {"S": zone},
    }


@lru_cache(maxsize=1)
def database():
    import boto3  # Included in the AWS Lambda Python runtime.
    return boto3.client("dynamodb")


def handler(event, context):
    try:
        response = process_request(event)
    except Exception:
        # Lambda logs uncaught exceptions. SDK messages can contain request data.
        raise RuntimeError("Location ingestion failed") from None
    if response["statusCode"] >= 400:
        logging.warning("Location ingestion returned HTTP %d", response["statusCode"])
    return response


def process_request(event):
    headers = event.get("headers") or {}
    if not authorized(headers.get("authorization", "")):
        return {"statusCode": 401, "headers": {"www-authenticate": "Bearer"}}
    if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return {"statusCode": 415}
    try:
        item = item_from(event)
    except (ValueError, KeyError, TypeError, OverflowError, InvalidOperation, RecursionError):
        return {"statusCode": 400}

    client = database()
    try:
        client.put_item(TableName=os.environ["TABLE_NAME"], Item=item,
                        ConditionExpression="attribute_not_exists(device_id)")
    except client.exceptions.ConditionalCheckFailedException:
        pass  # The first point for this device and instant is authoritative.
    except client.exceptions.ClientError:
        return {"statusCode": 503}
    return {"statusCode": 204}
