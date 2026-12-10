"""End-to-end check of the SLA scan against the answer key written by scripts/seed.py.

Reads every order from PostgreSQL, every order's events from DynamoDB, evaluates, writes alerts,
then compares each order's status and issues with the expected ones. Writes results/bench.json.
"""
import json
import statistics
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from ordertrail.config import get_settings
from ordertrail.ddb_repo import EventRepo, day_of
from ordertrail.rds_repo import OrderRepo
from ordertrail.scan import run_scan
from ordertrail.sla import evaluate
from ordertrail.models import SlaStatus


def main():
    key = json.loads(Path("results/expected.json").read_text())
    now = datetime.fromisoformat(key["now"])
    s = get_settings()
    orders, events = OrderRepo.from_settings(s), EventRepo.from_settings(s)
    frm, to = now - timedelta(days=60), now + timedelta(seconds=1)

    runs = []
    for _ in range(3):
        out = run_scan(orders, events, s, frm, to, now=now)
        runs.append(out["seconds"])

    # Status-by-status comparison with the answer key.
    wrong, confusion = 0, Counter()
    expected_alerts = set()
    for page in orders.iter_pages(frm, to, s.scan_page_size):
        evs = events.events_for_many([o.order_id for o in page])
        for o in page:
            r = evaluate(o, evs[o.order_id], now, stuck_after_hours=s.stuck_after_hours, at_risk_ratio=s.at_risk_ratio)
            exp_status, exp_issues = key["expected"][o.order_id]
            if r.status.value != exp_status or [i.value for i in r.issues] != exp_issues:
                wrong += 1
                confusion[(exp_status, r.status.value)] += 1
            if SlaStatus(exp_status) in {SlaStatus.BREACHED, SlaStatus.STUCK, SlaStatus.AT_RISK} or exp_issues:
                expected_alerts.add(o.order_id)

    stored = {it["sk"].removeprefix("ORDER#") for it in events.alerts_for(day_of(now))}
    result = {
        "orders": out["orders"], "events": key["events"], "pages": out["pages"],
        "scan_seconds_runs": runs, "scan_seconds_median": statistics.median(runs),
        "orders_per_second": round(out["orders"] / statistics.median(runs)),
        "status_mismatches": wrong, "confusion": {f"{a}->{b}": n for (a, b), n in confusion.items()},
        "expected_alerts": len(expected_alerts), "alerts_stored": len(stored),
        "missed_alerts": len(expected_alerts - stored), "false_alerts": len(stored - expected_alerts),
        "note": "local docker: postgres:16-alpine + amazon/dynamodb-local, BatchGetItem of per-order SUMMARY items, 100 keys per call, 16 calls in parallel",
    }
    Path("results/bench.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))
    orders.close()


if __name__ == "__main__":
    main()
