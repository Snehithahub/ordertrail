"""SLA scan: page orders out of RDS, fetch each page's tracking events from DynamoDB concurrently,
evaluate every order, write alerts back to DynamoDB and return per-warehouse / per-carrier summaries.

Run it from the API (POST /scans) or as a job:  python -m ordertrail.scan --days 7
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Settings, get_settings
from .ddb_repo import EventRepo, day_of
from .models import OrderSla
from .rds_repo import OrderRepo
from .sla import evaluate, needs_alert, summarise

log = logging.getLogger("ordertrail.scan")


def run_scan(orders: OrderRepo, events: EventRepo, s: Settings, created_from: datetime, created_to: datetime,
             now: datetime | None = None, warehouse_id: str | None = None, write_alerts: bool = True) -> dict:
    now = now or datetime.now(timezone.utc)
    t0 = time.perf_counter()
    results: list[OrderSla] = []
    pages = 0
    for page in orders.iter_pages(created_from, created_to, s.scan_page_size, warehouse_id):
        pages += 1
        by_order = events.events_for_many([o.order_id for o in page])
        results.extend(evaluate(o, by_order[o.order_id], now, stuck_after_hours=s.stuck_after_hours,
                                at_risk_ratio=s.at_risk_ratio) for o in page)
    alerts = [r for r in results if needs_alert(r)]
    written = events.write_alerts(day_of(now), alerts) if write_alerts and alerts else 0
    took = round(time.perf_counter() - t0, 3)
    log.info("scan done orders=%d pages=%d alerts=%d seconds=%s", len(results), pages, len(alerts), took)
    report = {
        "window": {"from": created_from.isoformat(), "to": created_to.isoformat()},
        "orders": len(results),
        "pages": pages,
        "alerts": len(alerts),
        "alerts_written": written,
        "seconds": took,
        "by_warehouse": summarise(results, "warehouse_id"),
        "by_carrier": summarise(results, "carrier_id"),
    }
    if s.report_dir:
        path = Path(s.report_dir) / f"scan-{now:%Y%m%dT%H%M%SZ}.json"
        path.write_text(json.dumps(report | {"alert_orders": [r.order_id for r in alerts]}, default=str))
        report["report_file"] = str(path)
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="Run the delivery SLA scan")
    ap.add_argument("--days", type=int, default=7, help="scan orders created in the last N days")
    ap.add_argument("--dry-run", action="store_true", help="do not write alerts")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = get_settings()
    now = datetime.now(timezone.utc)
    orders, events = OrderRepo.from_settings(s), EventRepo.from_settings(s)
    try:
        out = run_scan(orders, events, s, now - timedelta(days=a.days), now, now, write_alerts=not a.dry_run)
        print(json.dumps({k: v for k, v in out.items() if k != "by_carrier"}, indent=2, default=str))
    finally:
        orders.close()


if __name__ == "__main__":
    main()
