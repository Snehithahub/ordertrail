from datetime import timedelta

import pytest

from ordertrail.models import EventType as T
from ordertrail.models import Issue, Order, SlaStatus, TrackingEvent
from ordertrail.sla import evaluate, needs_alert, summarise
from ordertrail.synth import generate

H = lambda h: timedelta(hours=h)  # noqa: E731


def order(now, age_h=10, sla_h=48, **kw):
    created = now - H(age_h)
    return Order(order_id=kw.get("oid", "O1"), customer_id="C1", warehouse_id=kw.get("wh", "WH-HYD"),
                 carrier_id=kw.get("carrier", "C-FAST"), amount_paise=100, created_at=created,
                 promised_by=created + H(sla_h))


def ev(o, typ, h, i=None):
    return TrackingEvent(event_id=f"{o.order_id}-{i if i is not None else typ.value}", order_id=o.order_id,
                         type=typ, at=o.created_at + H(h))


def test_delivered_on_time(now):
    o = order(now, age_h=100)
    r = evaluate(o, [ev(o, T.SHIPPED, 2), ev(o, T.DELIVERED, 40)], now)
    assert r.status is SlaStatus.DELIVERED_ON_TIME and r.hours_late == 0 and not needs_alert(r)


def test_delivered_late_reports_hours(now):
    o = order(now, age_h=100)
    r = evaluate(o, [ev(o, T.SHIPPED, 2), ev(o, T.DELIVERED, 58.5)], now)
    assert r.status is SlaStatus.DELIVERED_LATE and r.hours_late == 10.5


def test_delivered_exactly_on_promise_is_on_time(now):
    o = order(now, age_h=100)
    assert evaluate(o, [ev(o, T.DELIVERED, 48)], now).status is SlaStatus.DELIVERED_ON_TIME


def test_no_events_before_promise_is_not_shipped(now):
    assert evaluate(order(now, age_h=5), [], now).status is SlaStatus.NOT_SHIPPED


def test_no_events_after_promise_is_breached(now):
    r = evaluate(order(now, age_h=60), [], now)
    assert r.status is SlaStatus.BREACHED and needs_alert(r)


def test_open_after_promise_is_breached_with_hours(now):
    o = order(now, age_h=60)
    r = evaluate(o, [ev(o, T.SHIPPED, 2), ev(o, T.IN_TRANSIT, 55)], now)
    assert r.status is SlaStatus.BREACHED and r.hours_late == 12


def test_silent_shipment_is_stuck(now):
    o = order(now, age_h=70, sla_h=96)
    r = evaluate(o, [ev(o, T.SHIPPED, 5)], now)
    assert r.status is SlaStatus.STUCK


def test_stuck_threshold_is_configurable(now):
    o = order(now, age_h=70, sla_h=96)
    assert evaluate(o, [ev(o, T.SHIPPED, 5)], now, stuck_after_hours=100).status is SlaStatus.ON_TRACK


def test_at_risk_when_most_time_used_and_not_out_for_delivery(now):
    o = order(now, age_h=43, sla_h=48)
    assert evaluate(o, [ev(o, T.IN_TRANSIT, 40)], now).status is SlaStatus.AT_RISK


def test_out_for_delivery_late_in_window_is_on_track(now):
    o = order(now, age_h=43, sla_h=48)
    assert evaluate(o, [ev(o, T.IN_TRANSIT, 30), ev(o, T.OUT_FOR_DELIVERY, 42)], now).status is SlaStatus.ON_TRACK


def test_returned_with_exception(now):
    o = order(now, age_h=100)
    r = evaluate(o, [ev(o, T.SHIPPED, 3), ev(o, T.EXCEPTION, 20), ev(o, T.RETURNED, 30)], now)
    assert r.status is SlaStatus.RETURNED and r.issues == [Issue.CARRIER_EXCEPTION] and needs_alert(r)


def test_out_of_order_events_flagged_but_status_kept(now):
    o = order(now, age_h=100)
    r = evaluate(o, [ev(o, T.PICKED, 1), ev(o, T.DELIVERED, 40), ev(o, T.SHIPPED, 45)], now)
    assert r.status is SlaStatus.DELIVERED_ON_TIME and Issue.OUT_OF_ORDER in r.issues


def test_event_before_order_flagged(now):
    o = order(now, age_h=100)
    r = evaluate(o, [ev(o, T.PICKED, -2), ev(o, T.DELIVERED, 40)], now)
    assert Issue.EVENT_BEFORE_ORDER in r.issues


def test_input_order_of_events_does_not_matter(now):
    o = order(now, age_h=100)
    evs = [ev(o, T.PICKED, 1), ev(o, T.SHIPPED, 3), ev(o, T.DELIVERED, 40)]
    assert evaluate(o, evs, now) == evaluate(o, list(reversed(evs)), now)


def test_repeated_in_transit_is_not_out_of_order(now):
    o = order(now, age_h=30)
    evs = [ev(o, T.SHIPPED, 1), ev(o, T.IN_TRANSIT, 5, 1), ev(o, T.IN_TRANSIT, 20, 2)]
    assert evaluate(o, evs, now).issues == []


def test_summarise_rates_and_percentiles(now):
    rs = []
    for i, late in enumerate([0, 0, 0, 5, 15]):
        o = order(now, age_h=100, oid=f"O{i}")
        rs.append(evaluate(o, [ev(o, T.DELIVERED, 48 + late)], now))
    row = summarise(rs)[0]
    assert row["orders"] == 5 and row["on_time_rate"] == 0.6
    assert row["late_hours_p50"] == 10 and row["late_hours_p90"] == 14


def test_summarise_by_carrier_and_no_deliveries(now):
    rs = [evaluate(order(now, age_h=5, oid="A", carrier="C-STD"), [], now)]
    row = summarise(rs, "carrier_id")[0]
    assert row["carrier_id"] == "C-STD" and row["on_time_rate"] is None and row["late_hours_p50"] is None


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_matches_answer_key_on_synthetic_data(now, seed):
    data = generate(3000, now, seed=seed)
    by = {}
    for e in data.events:
        by.setdefault(e.order_id, []).append(e)
    for o in data.orders:
        r = evaluate(o, by.get(o.order_id, []), now)
        assert (r.status, r.issues) == data.expected[o.order_id], data.scenario[o.order_id]
