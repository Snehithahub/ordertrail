"""Deterministic synthetic data with known answers.

Every order is generated from a scenario, so we know the status (and issues) the scan should return.
Used by tests, scripts/seed.py and scripts/bench.py.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .models import EventType as T
from .models import Issue, Order, SlaStatus, TrackingEvent

WAREHOUSES = [("WH-HYD", "Hyderabad"), ("WH-BLR", "Bengaluru"), ("WH-MUM", "Mumbai"), ("WH-DEL", "Delhi")]
CARRIERS = [("C-FAST", "FastShip", 48), ("C-STD", "StandardPost", 72), ("C-ECO", "EcoFreight", 96)]
SLA = {c: h for c, _, h in CARRIERS}

# scenario -> (weight, expected status, expected issues)
SCENARIOS = {
    "on_time": (58, SlaStatus.DELIVERED_ON_TIME, []),
    "late": (12, SlaStatus.DELIVERED_LATE, []),
    "on_track": (8, SlaStatus.ON_TRACK, []),
    "at_risk": (4, SlaStatus.AT_RISK, []),
    "breached": (4, SlaStatus.BREACHED, []),
    "stuck": (3, SlaStatus.STUCK, []),
    "not_shipped": (3, SlaStatus.NOT_SHIPPED, []),
    "returned": (2, SlaStatus.RETURNED, [Issue.CARRIER_EXCEPTION]),
    "out_of_order": (3, SlaStatus.DELIVERED_ON_TIME, [Issue.OUT_OF_ORDER]),
    "event_before_order": (3, SlaStatus.DELIVERED_ON_TIME, [Issue.EVENT_BEFORE_ORDER]),
}


@dataclass
class Synth:
    orders: list[Order] = field(default_factory=list)
    events: list[TrackingEvent] = field(default_factory=list)
    expected: dict[str, tuple[SlaStatus, list[Issue]]] = field(default_factory=dict)
    scenario: dict[str, str] = field(default_factory=dict)


def generate(n: int, now: datetime, seed: int = 7) -> Synth:
    rnd = random.Random(seed)
    names, weights = list(SCENARIOS), [SCENARIOS[k][0] for k in SCENARIOS]
    out = Synth()
    for i in range(n):
        sc = rnd.choices(names, weights)[0]
        # Stuck needs a long promise (96 h) so the shipment can be silent for 48 h before the promise passes.
        carrier = "C-ECO" if sc == "stuck" else rnd.choice(list(SLA))
        sla = SLA[carrier]
        oid = f"ORD-{i:07d}"
        H = lambda h: timedelta(hours=h)  # noqa: E731
        ages = {"on_track": 0.3 * sla, "at_risk": 0.9 * sla, "stuck": 0.7 * sla, "not_shipped": 0.2 * sla,
                "breached": sla + 12}
        age = ages.get(sc, sla + rnd.uniform(36, 240))  # finished orders: every event is in the past
        created = now - H(age)
        order = Order(order_id=oid, customer_id=f"CUS-{rnd.randrange(50_000):05d}",
                      warehouse_id=rnd.choice(WAREHOUSES)[0], carrier_id=carrier,
                      amount_paise=rnd.randrange(10_000, 5_000_000), created_at=created, promised_by=created + H(sla))
        steps: list[tuple[T, float]]
        if sc in ("on_time", "out_of_order", "event_before_order"):
            steps = [(T.PICKED, 2), (T.SHIPPED, 6), (T.IN_TRANSIT, 20), (T.OUT_FOR_DELIVERY, sla - 8),
                     (T.DELIVERED, sla - rnd.uniform(1, 6))]
            if sc == "out_of_order":       # carrier sends SHIPPED with a timestamp after DELIVERED
                steps[1] = (T.SHIPPED, sla - 0.5)
            if sc == "event_before_order":  # clock skew: PICKED stamped before the order existed
                steps[0] = (T.PICKED, -1)
        elif sc == "late":
            steps = [(T.PICKED, 2), (T.SHIPPED, 6), (T.IN_TRANSIT, 20), (T.OUT_FOR_DELIVERY, sla + 0.5),
                     (T.DELIVERED, sla + rnd.uniform(1, 30))]
        elif sc == "on_track":
            steps = [(T.PICKED, 1), (T.SHIPPED, 3)]
        elif sc == "at_risk":
            steps = [(T.PICKED, 1), (T.SHIPPED, 3), (T.IN_TRANSIT, age - 5)]
        elif sc == "breached":
            steps = [(T.PICKED, 1), (T.SHIPPED, 3), (T.IN_TRANSIT, age - 6)]
        elif sc == "stuck":
            steps = [(T.PICKED, 1), (T.SHIPPED, 5)]
        elif sc == "returned":
            steps = [(T.PICKED, 1), (T.SHIPPED, 4), (T.EXCEPTION, 30), (T.RETURNED, 50)]
        else:  # not_shipped
            steps = []
        for j, (typ, h) in enumerate(steps):
            out.events.append(TrackingEvent(event_id=f"{oid}-E{j}", order_id=oid, type=typ, at=created + H(h),
                                            location=order.warehouse_id if j == 0 else None))
        out.orders.append(order)
        st, iss = SCENARIOS[sc][1], SCENARIOS[sc][2]
        out.expected[oid] = (st, list(iss))
        out.scenario[oid] = sc
    return out
