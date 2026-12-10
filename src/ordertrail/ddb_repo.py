"""Tracking events and alerts live in one DynamoDB table (single-table design).

    pk = ORDER#<order_id>   sk = EVENT#<event_id>   -> one tracking event, full detail (source of truth)
    pk = ORDER#<order_id>   sk = SUMMARY            -> compact list of that order's events, for the scan
    pk = ALERT#<yyyy-mm-dd> sk = ORDER#<order_id>   -> one alert raised by the SLA scan that day

Each event is written in one transaction with the order's SUMMARY item: the event Put carries a condition
(attribute_not_exists), so a carrier retrying a webhook cannot create a duplicate, and the summary is only
appended to when the event is new. The scan then reads SUMMARY items with BatchGetItem, 100 orders per
request, instead of one Query per order (see README, "Why the summary item").
Alerts expire through DynamoDB TTL (attribute expires_at) after 30 days.
"""
from __future__ import annotations

import random
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config
from botocore.exceptions import ClientError

from .config import Settings
from .models import OrderSla, TrackingEvent

ALERT_TTL_DAYS = 30
BATCH_GET_MAX = 100  # DynamoDB BatchGetItem limit


class DuplicateEvent(Exception):
    """Same event_id already stored with the same content (safe retry)."""


class ConflictingEvent(Exception):
    """Same event_id already stored with different content."""


def _event_item(e: TrackingEvent) -> dict:
    item = {"pk": f"ORDER#{e.order_id}", "sk": f"EVENT#{e.event_id}", "type": e.type.value,
            "at": e.at.astimezone(timezone.utc).isoformat(), "event_id": e.event_id, "order_id": e.order_id}
    if e.location:
        item["location"] = e.location
    if e.note:
        item["note"] = e.note
    return item


def _summary_entry(e: TrackingEvent) -> dict:
    return {"id": e.event_id, "t": e.type.value, "at": e.at.astimezone(timezone.utc).isoformat()}


def summary_item(order_id: str, events: list[TrackingEvent]) -> dict:
    """Bulk-load helper (seed script); the API builds the same item one event at a time."""
    return {"pk": f"ORDER#{order_id}", "sk": "SUMMARY", "evts": [_summary_entry(e) for e in events]}


def _events_from_summary(order_id: str, item: dict | None) -> list[TrackingEvent]:
    if not item:
        return []
    return [TrackingEvent(event_id=x["id"], order_id=order_id, type=x["t"], at=datetime.fromisoformat(x["at"]))
            for x in item.get("evts", [])]


def _event_from_item(it: dict) -> TrackingEvent:
    return TrackingEvent(event_id=it["event_id"], order_id=it["order_id"], type=it["type"],
                         at=datetime.fromisoformat(it["at"]), location=it.get("location"), note=it.get("note"))


class EventRepo:
    def __init__(self, table, max_workers: int = 16):
        self.table = table
        self.max_workers = max_workers

    @classmethod
    def from_settings(cls, s: Settings) -> "EventRepo":
        # Adaptive retry mode backs off on throttling (ProvisionedThroughputExceeded / ThrottlingException).
        cfg = Config(retries={"max_attempts": 8, "mode": "adaptive"}, max_pool_connections=32,
                     connect_timeout=3, read_timeout=10)
        res = boto3.resource("dynamodb", region_name=s.aws_region, endpoint_url=s.ddb_endpoint_url, config=cfg)
        return cls(res.Table(s.ddb_table))

    def ping(self) -> bool:
        self.table.load()  # DescribeTable
        return self.table.table_status == "ACTIVE"

    # ---- events -------------------------------------------------------------------------------
    def put_event(self, e: TrackingEvent) -> None:
        item = _event_item(e)
        client = self.table.meta.client  # resource client: accepts plain Python values
        try:
            client.transact_write_items(TransactItems=[
                {"Put": {"TableName": self.table.name, "Item": item,
                         "ConditionExpression": "attribute_not_exists(pk)"}},
                {"Update": {"TableName": self.table.name, "Key": {"pk": item["pk"], "sk": "SUMMARY"},
                            "UpdateExpression": "SET evts = list_append(if_not_exists(evts, :empty), :new)",
                            "ExpressionAttributeValues": {":empty": [], ":new": [_summary_entry(e)]}}},
            ])
        except ClientError as err:
            reasons = [r.get("Code") for r in err.response.get("CancellationReasons", [])]
            if err.response["Error"]["Code"] != "TransactionCanceledException" or reasons[:1] != ["ConditionalCheckFailed"]:
                raise
            old = self.table.get_item(Key={"pk": item["pk"], "sk": item["sk"]}, ConsistentRead=True).get("Item", {})
            if old == item:
                raise DuplicateEvent(e.event_id) from None
            raise ConflictingEvent(e.event_id) from None

    def events_for(self, order_id: str) -> list[TrackingEvent]:
        items, kwargs = [], {"KeyConditionExpression": Key("pk").eq(f"ORDER#{order_id}") & Key("sk").begins_with("EVENT#")}
        while True:
            page = self.table.query(**kwargs)
            items.extend(page["Items"])
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return [_event_from_item(it) for it in items]

    def events_for_many(self, order_ids: list[str]) -> dict[str, list[TrackingEvent]]:
        """Read SUMMARY items with BatchGetItem (100 keys per request), chunks in parallel."""
        chunks = [order_ids[i:i + BATCH_GET_MAX] for i in range(0, len(order_ids), BATCH_GET_MAX)]
        found: dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=self.max_workers) as ex:
            for part in ex.map(self._batch_get_summaries, chunks):
                found.update(part)
        return {oid: _events_from_summary(oid, found.get(oid)) for oid in order_ids}

    def _batch_get_summaries(self, order_ids: list[str]) -> dict[str, dict]:
        client = self.table.meta.client
        request = {self.table.name: {"Keys": [{"pk": f"ORDER#{o}", "sk": "SUMMARY"} for o in order_ids],
                                     "ProjectionExpression": "pk, evts"}}
        out: dict[str, dict] = {}
        for attempt in range(8):
            resp = client.batch_get_item(RequestItems=request)
            for it in resp["Responses"].get(self.table.name, []):
                out[it["pk"].removeprefix("ORDER#")] = it
            request = resp.get("UnprocessedKeys") or {}
            if not request:
                return out
            # Partial result under throttling: retry only the unprocessed keys, with jittered backoff.
            time.sleep(min(2.0, 0.05 * 2 ** attempt) * random.uniform(0.5, 1.0))
        raise RuntimeError(f"BatchGetItem left {len(request[self.table.name]['Keys'])} keys unprocessed")

    # ---- alerts -------------------------------------------------------------------------------
    def write_alerts(self, day: date, results: list[OrderSla]) -> int:
        """Upsert one alert per order per day; re-running a scan overwrites, never duplicates."""
        expires = int(time.time()) + ALERT_TTL_DAYS * 86400
        n = 0
        with self.table.batch_writer(overwrite_by_pkeys=["pk", "sk"]) as bw:
            for r in results:
                item = {"pk": f"ALERT#{day.isoformat()}", "sk": f"ORDER#{r.order_id}", "status": r.status.value,
                        "issues": [i.value for i in r.issues], "warehouse_id": r.warehouse_id,
                        "carrier_id": r.carrier_id, "promised_by": r.promised_by.isoformat(), "expires_at": expires}
                if r.hours_late is not None:
                    item["hours_late"] = Decimal(str(r.hours_late))  # DynamoDB numbers must be Decimal, not float
                bw.put_item(Item=item)
                n += 1
        return n

    def alerts_for(self, day: date) -> list[dict]:
        items, kwargs = [], {"KeyConditionExpression": Key("pk").eq(f"ALERT#{day.isoformat()}")}
        while True:
            page = self.table.query(**kwargs)
            items.extend(page["Items"])
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def create_table(client, name: str) -> None:
    """Used by local setup and tests. On AWS the table comes from Terraform (infra/terraform/dynamodb.tf)."""
    try:
        client.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                                  {"AttributeName": "sk", "AttributeType": "S"}],
                            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                                       {"AttributeName": "sk", "KeyType": "RANGE"}])
        client.get_waiter("table_exists").wait(TableName=name)
    except ClientError as err:
        if err.response["Error"]["Code"] != "ResourceInUseException":
            raise


def day_of(dt: datetime) -> date:
    return dt.astimezone(timezone.utc).date()

