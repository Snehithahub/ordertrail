"""Against real PostgreSQL and DynamoDB Local (skipped if they are not running)."""
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError

from ordertrail.ddb_repo import ConflictingEvent, DuplicateEvent, day_of
from ordertrail.models import EventType, SlaStatus, TrackingEvent
from ordertrail.scan import run_scan
from ordertrail.sla import evaluate, needs_alert

pytestmark = pytest.mark.integration


def test_keyset_pagination_returns_every_order_once(loaded, now):
    s, orders, _, data = loaded
    seen = [o.order_id for page in orders.iter_pages(now - timedelta(days=60), now, 50) for o in page]
    assert len(seen) == len(set(seen)) == len(data.orders)
    created = {o.order_id: o.created_at for o in data.orders}
    assert seen == sorted(seen, key=lambda oid: (created[oid], oid))


def test_pagination_filters_by_warehouse(loaded, now):
    _, orders, _, data = loaded
    got = {o.order_id for p in orders.iter_pages(now - timedelta(days=60), now, 37, "WH-HYD") for o in p}
    assert got == {o.order_id for o in data.orders if o.warehouse_id == "WH-HYD"}


def test_cancelled_orders_are_skipped(loaded, now):
    s, orders, _, data = loaded
    victim = data.orders[0].order_id
    with orders.pool.connection() as c:
        c.execute("UPDATE orders SET cancelled = TRUE WHERE order_id = %s", (victim,))
    try:
        ids = {o.order_id for p in orders.iter_pages(now - timedelta(days=60), now, 100) for o in p}
        assert victim not in ids and orders.get(victim) is None and orders.exists(victim)
    finally:
        with orders.pool.connection() as c:
            c.execute("UPDATE orders SET cancelled = FALSE WHERE order_id = %s", (victim,))


def test_batch_get_matches_per_order_query(loaded):
    _, _, events, data = loaded
    ids = [o.order_id for o in data.orders[:250]] + ["ORD-DOES-NOT-EXIST"]   # 3 BatchGetItem chunks
    many = events.events_for_many(ids)
    assert many["ORD-DOES-NOT-EXIST"] == []
    for oid in ids[:250]:
        a = sorted((e.event_id, e.type, e.at) for e in many[oid])
        b = sorted((e.event_id, e.type, e.at) for e in events.events_for(oid))
        assert a == b


def test_scan_end_to_end_matches_answer_key(loaded, now):
    s, orders, events, data = loaded
    out = run_scan(orders, events, s, now - timedelta(days=60), now + timedelta(seconds=1), now=now)
    assert out["orders"] == len(data.orders) and out["pages"] >= 8
    expected_alerts = {oid for oid, (st, iss) in data.expected.items()
                       if st in (SlaStatus.BREACHED, SlaStatus.STUCK, SlaStatus.AT_RISK) or iss}
    stored = {a["sk"].removeprefix("ORDER#") for a in events.alerts_for(day_of(now))}
    assert stored == expected_alerts
    # Re-running overwrites the same alert items instead of duplicating them.
    run_scan(orders, events, s, now - timedelta(days=60), now + timedelta(seconds=1), now=now)
    assert len(events.alerts_for(day_of(now))) == len(expected_alerts)
    assert sum(r["orders"] for r in out["by_warehouse"]) == len(data.orders)


def test_dry_run_writes_no_alerts(loaded, now):
    s, orders, events, _ = loaded
    day = day_of(now + timedelta(days=3))
    run_scan(orders, events, s, now - timedelta(days=60), now, now=now + timedelta(days=3), write_alerts=False)
    assert events.alerts_for(day) == []


def test_put_event_is_idempotent_and_updates_summary(loaded, now):
    _, orders, events, data = loaded
    o = next(o for o in data.orders if data.scenario[o.order_id] == "not_shipped")
    e = TrackingEvent(event_id=f"{o.order_id}-NEW", order_id=o.order_id, type=EventType.PICKED, at=now)
    events.put_event(e)
    with pytest.raises(DuplicateEvent):
        events.put_event(e)                                  # carrier retry: same content
    with pytest.raises(ConflictingEvent):
        events.put_event(e.model_copy(update={"type": EventType.SHIPPED}))   # same id, different content
    summary = events.events_for_many([o.order_id])[o.order_id]
    assert [x.event_id for x in summary] == [e.event_id]   # appended exactly once
    assert [x.event_id for x in events.events_for(o.order_id)] == [e.event_id]
    r = evaluate(o, summary, now)
    assert r.status is SlaStatus.ON_TRACK and not needs_alert(r)


def test_failed_transaction_leaves_no_partial_write(loaded, now):
    """If the Put's condition fails, the summary Update in the same transaction must not apply."""
    _, _, events, data = loaded
    o = data.orders[1]
    before = events.events_for_many([o.order_id])[o.order_id]
    existing = before[0]
    with pytest.raises((DuplicateEvent, ConflictingEvent)):
        events.put_event(TrackingEvent(event_id=existing.event_id, order_id=o.order_id,
                                       type=EventType.EXCEPTION, at=now))
    assert len(events.events_for_many([o.order_id])[o.order_id]) == len(before)


def test_other_dynamodb_errors_are_not_swallowed(now):
    class Boom:
        name = "t"
        meta = type("M", (), {"client": type("C", (), {"transact_write_items": staticmethod(
            lambda **_: (_ for _ in ()).throw(ClientError({"Error": {"Code": "ThrottlingException", "Message": "x"}},
                                                          "TransactWriteItems")))})()})()

    from ordertrail.ddb_repo import EventRepo
    with pytest.raises(ClientError):
        EventRepo(Boom()).put_event(TrackingEvent(event_id="E", order_id="O", type=EventType.PICKED, at=now))


def test_unprocessed_keys_are_retried(stores):
    from ordertrail.ddb_repo import EventRepo
    calls = []

    class Client:
        def batch_get_item(self, RequestItems):
            keys = RequestItems["t"]["Keys"]
            calls.append(len(keys))
            done, rest = keys[:1], keys[1:]          # throttled: only one key served per call
            resp = {"Responses": {"t": [{"pk": k["pk"], "evts": []} for k in done]}}
            if rest:
                resp["UnprocessedKeys"] = {"t": {"Keys": rest, "ProjectionExpression": "pk, evts"}}
            return resp

    table = type("T", (), {"name": "t", "meta": type("M", (), {"client": Client()})()})()
    out = EventRepo(table)._batch_get_summaries(["A", "B", "C"])
    assert set(out) == {"A", "B", "C"} and calls == [3, 2, 1]


def test_scan_writes_report_file(loaded, now, tmp_path):
    import json
    s, orders, events, _ = loaded
    out = run_scan(orders, events, s.model_copy(update={"report_dir": str(tmp_path)}),
                   now - timedelta(days=60), now, now=now, write_alerts=False)
    saved = json.loads(open(out["report_file"]).read())
    assert saved["orders"] == out["orders"] and len(saved["alert_orders"]) == out["alerts"]
