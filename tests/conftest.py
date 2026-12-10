import os
import uuid
from datetime import datetime, timezone

import pytest

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

PG_DSN = os.environ.get("OT_TEST_PG_DSN", "postgresql://ordertrail:ordertrail@localhost:5442/ordertrail")
DDB_URL = os.environ.get("OT_TEST_DDB_URL", "http://localhost:8042")


@pytest.fixture
def now():
    return NOW


def _reachable() -> bool:
    try:
        import psycopg
        import urllib.request
        psycopg.connect(PG_DSN, connect_timeout=2).close()
        urllib.request.urlopen(DDB_URL, timeout=2)
    except Exception as e:  # noqa: BLE001
        # DynamoDB Local answers / with HTTP 400; that still means it is up.
        return type(e).__name__ == "HTTPError"
    return True


@pytest.fixture(scope="session")
def stores():
    """Real PostgreSQL + DynamoDB Local, each test session in its own DynamoDB table."""
    if not _reachable():
        pytest.skip("PostgreSQL/DynamoDB Local not running (docker compose up -d db dynamodb)")
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "local")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "local")
    import boto3
    import psycopg
    from ordertrail.config import Settings
    from ordertrail.ddb_repo import EventRepo, create_table
    from ordertrail.rds_repo import OrderRepo

    # Tests get their own database and DynamoDB table, so they never wipe seeded dev data.
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    with psycopg.connect(PG_DSN, autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = 'ordertrail_test'").fetchone():
            c.execute("CREATE DATABASE ordertrail_test")
    test_dsn = make_conninfo(**(conninfo_to_dict(PG_DSN) | {"dbname": "ordertrail_test"}))

    table = f"ot-test-{uuid.uuid4().hex[:8]}"
    s = Settings(pg_dsn=test_dsn, ddb_endpoint_url=DDB_URL, ddb_table=table, scan_page_size=50)
    client = boto3.client("dynamodb", region_name=s.aws_region, endpoint_url=DDB_URL)
    create_table(client, table)
    with psycopg.connect(test_dsn) as c:
        c.execute(open("sql/schema.sql").read())
    orders, events = OrderRepo.from_settings(s), EventRepo.from_settings(s)
    yield s, orders, events
    orders.close()
    client.delete_table(TableName=table)


@pytest.fixture
def loaded(stores, now):
    """Seed 400 synthetic orders (needs 4+ RDS pages and 4+ BatchGetItem chunks)."""
    import psycopg
    from ordertrail.ddb_repo import _event_item, summary_item
    from ordertrail.synth import CARRIERS, WAREHOUSES, generate

    s, orders, events = stores
    data = generate(400, now, seed=11)
    with psycopg.connect(s.pg_dsn) as c:
        c.execute("TRUNCATE orders, carriers, warehouses")
        with c.cursor() as cur:
            cur.executemany("INSERT INTO warehouses VALUES (%s, %s)", WAREHOUSES)
            cur.executemany("INSERT INTO carriers VALUES (%s, %s, %s)", CARRIERS)
            cur.executemany("INSERT INTO orders (order_id, customer_id, warehouse_id, carrier_id, amount_paise, "
                            "created_at, promised_by) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                            [(o.order_id, o.customer_id, o.warehouse_id, o.carrier_id, o.amount_paise,
                              o.created_at, o.promised_by) for o in data.orders])
    # Start every test from an empty table (earlier tests add events through the API).
    keys, kwargs = [], {"ProjectionExpression": "pk, sk"}
    while True:
        page = events.table.scan(**kwargs)
        keys.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    with events.table.batch_writer() as bw:
        for k in keys:
            bw.delete_item(Key=k)
    by_order = {}
    with events.table.batch_writer() as bw:
        for e in data.events:
            bw.put_item(Item=_event_item(e))
            by_order.setdefault(e.order_id, []).append(e)
        for oid, evs in by_order.items():
            bw.put_item(Item=summary_item(oid, evs))
    return s, orders, events, data
