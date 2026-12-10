from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from ordertrail.api import create_app

pytestmark = pytest.mark.integration
KEY = {"X-API-Key": "test-key"}


@pytest.fixture
def client(loaded):
    s, orders, events, data = loaded
    with TestClient(create_app(orders, events, s, api_key="test-key")) as c:
        yield c, data


def test_health_does_not_touch_databases():
    app = create_app(orders=object(), events=object(), api_key=None)   # repos would explode if used
    with TestClient(app) as c:
        assert c.get("/health").json() == {"status": "ok"}


def test_ready_checks_both_stores(client):
    c, _ = client
    r = c.get("/ready")
    assert r.status_code == 200 and r.json()["checks"] == {"rds": "ok", "dynamodb": "ok"}


def test_ready_reports_degraded_store():
    class Down:
        def ping(self):
            raise ConnectionError("nope")

    class Up:
        def ping(self):
            return True

    with TestClient(create_app(orders=Up(), events=Down())) as c:
        r = c.get("/ready")
    assert r.status_code == 503 and r.json()["checks"]["dynamodb"].startswith("down")


def test_post_event_lifecycle(client, now):
    c, data = client
    oid = next(o for o, sc in data.scenario.items() if sc == "on_track")
    body = {"event_id": f"{oid}-API1", "order_id": oid, "type": "IN_TRANSIT", "at": now.isoformat()}
    assert c.post("/events", json=body).status_code == 401                       # no key
    assert c.post("/events", json=body, headers={"X-API-Key": "wrong"}).status_code == 401
    assert c.post("/events", json=body, headers=KEY).status_code == 201
    r = c.post("/events", json=body, headers=KEY)
    assert r.status_code == 200 and r.json()["status"] == "duplicate"
    assert c.post("/events", json=body | {"type": "DELIVERED"}, headers=KEY).status_code == 409
    order = c.get(f"/orders/{oid}").json()
    assert f"{oid}-API1" in [e["event_id"] for e in order["events"]]


def test_event_for_unknown_order_is_rejected(client, now):
    c, _ = client
    body = {"event_id": "X1", "order_id": "ORD-NOPE", "type": "PICKED", "at": now.isoformat()}
    assert c.post("/events", json=body, headers=KEY).status_code == 404


def test_invalid_event_is_422(client):
    c, _ = client
    r = c.post("/events", json={"event_id": "X", "order_id": "O", "type": "PICKED", "at": "2026-12-10T10:00"},
               headers=KEY)
    assert r.status_code == 422


def test_get_order(client):
    c, data = client
    oid = next(o for o, sc in data.scenario.items() if sc == "late")
    r = c.get(f"/orders/{oid}").json()
    assert r["sla"]["status"] == "delivered_late" and r["sla"]["hours_late"] > 0
    assert c.get("/orders/ORD-NOPE").status_code == 404


def test_scan_endpoint_and_alerts(client, now):
    c, data = client
    body = {"created_from": (now - timedelta(days=30)).isoformat(), "created_to": now.isoformat()}
    assert c.post("/scans", json=body).status_code == 401
    out = c.post("/scans", json=body, headers=KEY).json()
    assert out["orders"] > 0 and out["alerts"] == out["alerts_written"]
    alerts = c.get("/alerts").json()
    assert alerts["count"] >= out["alerts"] and "expires_at" not in alerts["alerts"][0]


@pytest.mark.parametrize("frm,to", [
    ("2026-12-10T00:00:00+00:00", "2026-12-09T00:00:00+00:00"),    # reversed
    ("2026-10-01T00:00:00+00:00", "2026-12-09T00:00:00+00:00"),    # > 31 days
    ("2026-12-01T00:00:00", "2026-12-09T00:00:00"),                # no timezone
])
def test_bad_scan_windows(client, frm, to):
    c, _ = client
    assert c.post("/scans", json={"created_from": frm, "created_to": to}, headers=KEY).status_code == 422
    assert c.get("/reports/sla", params={"created_from": frm, "created_to": to}).status_code == 422


def test_report_by_carrier(client, now):
    c, _ = client
    r = c.get("/reports/sla", params={"created_from": (now - timedelta(days=30)).isoformat(),
                                      "created_to": now.isoformat(), "group_by": "carrier_id"}).json()
    assert {row["carrier_id"] for row in r["rows"]} <= {"C-FAST", "C-STD", "C-ECO"} and r["rows"]


def test_request_id_header(client):
    c, _ = client
    assert c.get("/health", headers={"x-request-id": "abc"}).headers["x-request-id"] == "abc"
