"""The core operation: join one RDS order with its DynamoDB tracking events and decide its SLA status.

Pure functions, no I/O, so they are fast to test and the scan can run them on thousands of orders per page.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from statistics import quantiles

from .models import STAGE, EventType, Issue, Order, OrderSla, SlaStatus, TrackingEvent


def _hours(a: datetime, b: datetime) -> float:
    return (a - b).total_seconds() / 3600


def evaluate(order: Order, events: list[TrackingEvent], now: datetime, *,
             stuck_after_hours: float = 48.0, at_risk_ratio: float = 0.8) -> OrderSla:
    events = sorted(events, key=lambda e: (e.at, e.event_id))
    issues: list[Issue] = []

    # Data-quality checks across the two stores.
    if any(e.at < order.created_at for e in events):
        issues.append(Issue.EVENT_BEFORE_ORDER)
    best = 0
    for e in events:
        stage = STAGE.get(e.type)
        if stage is None:
            continue
        if stage < best:
            issues.append(Issue.OUT_OF_ORDER)
            break
        best = stage
    if any(e.type is EventType.EXCEPTION for e in events):
        issues.append(Issue.CARRIER_EXCEPTION)

    base = dict(order_id=order.order_id, warehouse_id=order.warehouse_id, carrier_id=order.carrier_id,
                promised_by=order.promised_by, issues=issues)
    if not events:
        status = SlaStatus.BREACHED if now > order.promised_by else SlaStatus.NOT_SHIPPED
        return OrderSla(status=status, **base)

    last = events[-1]
    base |= dict(last_event=last.type, last_event_at=last.at)

    delivered = next((e for e in events if e.type is EventType.DELIVERED), None)
    if delivered:
        late = _hours(delivered.at, order.promised_by)
        return OrderSla(status=SlaStatus.DELIVERED_LATE if late > 0 else SlaStatus.DELIVERED_ON_TIME,
                        delivered_at=delivered.at, hours_late=round(max(late, 0.0), 2), **base)
    if any(e.type is EventType.RETURNED for e in events):
        return OrderSla(status=SlaStatus.RETURNED, **base)

    # Open shipment.
    if now > order.promised_by:
        return OrderSla(status=SlaStatus.BREACHED, hours_late=round(_hours(now, order.promised_by), 2), **base)
    if _hours(now, last.at) >= stuck_after_hours:
        return OrderSla(status=SlaStatus.STUCK, **base)
    used = _hours(now, order.created_at) / max(_hours(order.promised_by, order.created_at), 1e-9)
    out_for_delivery = any(e.type is EventType.OUT_FOR_DELIVERY for e in events)
    if used >= at_risk_ratio and not out_for_delivery:
        return OrderSla(status=SlaStatus.AT_RISK, **base)
    return OrderSla(status=SlaStatus.ON_TRACK, **base)


ALERT_STATUSES = {SlaStatus.BREACHED, SlaStatus.STUCK, SlaStatus.AT_RISK}


def needs_alert(r: OrderSla) -> bool:
    return r.status in ALERT_STATUSES or bool(r.issues)


def summarise(results: list[OrderSla], key: str = "warehouse_id") -> list[dict]:
    """On-time rate and delivery-lateness percentiles per warehouse or carrier."""
    groups: dict[str, list[OrderSla]] = defaultdict(list)
    for r in results:
        groups[getattr(r, key)].append(r)
    out = []
    for k, rs in sorted(groups.items()):
        counts: dict[str, int] = defaultdict(int)
        for r in rs:
            counts[r.status.value] += 1
        delivered = counts[SlaStatus.DELIVERED_ON_TIME.value] + counts[SlaStatus.DELIVERED_LATE.value]
        late_hours = sorted(r.hours_late for r in rs if r.status is SlaStatus.DELIVERED_LATE and r.hours_late)
        p50 = p90 = None
        if len(late_hours) >= 2:
            qs = quantiles(late_hours, n=10, method="inclusive")
            p50, p90 = round(qs[4], 2), round(qs[8], 2)
        elif late_hours:
            p50 = p90 = late_hours[0]
        out.append({
            key: k,
            "orders": len(rs),
            "on_time_rate": round(counts[SlaStatus.DELIVERED_ON_TIME.value] / delivered, 4) if delivered else None,
            "late_hours_p50": p50,
            "late_hours_p90": p90,
            "counts": dict(sorted(counts.items())),
            "orders_with_issues": sum(1 for r in rs if r.issues),
        })
    return out
