"""Load synthetic orders into PostgreSQL and tracking events into DynamoDB.

    python scripts/seed.py --orders 20000
Writes results/expected.json (the answer key) for scripts/bench.py.
"""
import argparse
import io
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3
import psycopg

from ordertrail.config import get_settings
from ordertrail.ddb_repo import _event_item, create_table, summary_item
from ordertrail.synth import CARRIERS, WAREHOUSES, generate


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--orders", type=int, default=20000)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    s = get_settings()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    data = generate(a.orders, now, a.seed)

    t0 = time.perf_counter()
    with psycopg.connect(s.pg_dsn) as c:
        c.execute("TRUNCATE orders, carriers, warehouses")
        with c.cursor() as cur:
            cur.executemany("INSERT INTO warehouses VALUES (%s, %s)", WAREHOUSES)
            cur.executemany("INSERT INTO carriers VALUES (%s, %s, %s)", CARRIERS)
            with cur.copy("COPY orders (order_id, customer_id, warehouse_id, carrier_id, amount_paise, created_at, promised_by) FROM STDIN") as cp:
                for o in data.orders:
                    cp.write_row((o.order_id, o.customer_id, o.warehouse_id, o.carrier_id, o.amount_paise,
                                  o.created_at, o.promised_by))
    t_pg = time.perf_counter() - t0

    client = boto3.client("dynamodb", region_name=s.aws_region, endpoint_url=s.ddb_endpoint_url)
    try:
        client.delete_table(TableName=s.ddb_table)
        client.get_waiter("table_not_exists").wait(TableName=s.ddb_table)
    except client.exceptions.ResourceNotFoundException:
        pass
    create_table(client, s.ddb_table)
    table = boto3.resource("dynamodb", region_name=s.aws_region, endpoint_url=s.ddb_endpoint_url).Table(s.ddb_table)
    t0 = time.perf_counter()
    with table.batch_writer() as bw:
        by_order: dict[str, list] = {}
        for e in data.events:
            bw.put_item(Item=_event_item(e))
            by_order.setdefault(e.order_id, []).append(e)
        for oid, evs in by_order.items():
            bw.put_item(Item=summary_item(oid, evs))
    t_ddb = time.perf_counter() - t0

    Path("results").mkdir(exist_ok=True)
    Path("results/expected.json").write_text(json.dumps({
        "now": now.isoformat(), "orders": len(data.orders), "events": len(data.events),
        "expected": {k: [st.value, [i.value for i in iss]] for k, (st, iss) in data.expected.items()},
    }))
    print(f"seeded {len(data.orders)} orders into PostgreSQL in {t_pg:.1f}s, "
          f"{len(data.events)} events into DynamoDB in {t_ddb:.1f}s")


if __name__ == "__main__":
    main()
