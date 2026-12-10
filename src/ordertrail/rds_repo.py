"""Orders live in PostgreSQL (Amazon RDS in production).

On AWS the password is never in config: RDS manages the master secret in Secrets Manager and the
instance role may read only that secret. Connections use TLS (sslmode=require) and a pool.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime

import boto3
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import Settings
from .models import Order

ORDER_COLS = """o.order_id, o.customer_id, o.warehouse_id, o.carrier_id, o.amount_paise,
                o.created_at, o.promised_by"""


def build_conninfo(s: Settings) -> str:
    if s.pg_dsn:
        return s.pg_dsn
    if not (s.pg_host and s.pg_secret_arn):
        raise RuntimeError("set OT_PG_DSN, or OT_PG_HOST plus OT_PG_SECRET_ARN")
    sm = boto3.client("secretsmanager", region_name=s.aws_region)
    secret = json.loads(sm.get_secret_value(SecretId=s.pg_secret_arn)["SecretString"])
    # psycopg quotes these safely when passed as keyword-style conninfo parts.
    from psycopg.conninfo import make_conninfo
    return make_conninfo(host=s.pg_host, port=s.pg_port, dbname=s.pg_db, user=secret["username"],
                         password=secret["password"], sslmode="require", connect_timeout=5)


class OrderRepo:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    @classmethod
    def from_settings(cls, s: Settings) -> "OrderRepo":
        pool = ConnectionPool(build_conninfo(s), min_size=s.pg_pool_min, max_size=s.pg_pool_max,
                              kwargs={"row_factory": dict_row}, open=True)
        return cls(pool)

    def close(self) -> None:
        self.pool.close()

    def ping(self) -> bool:
        with self.pool.connection() as c:
            return c.execute("SELECT 1 AS ok").fetchone()["ok"] == 1

    def get(self, order_id: str) -> Order | None:
        with self.pool.connection() as c:
            row = c.execute(f"SELECT {ORDER_COLS} FROM orders o WHERE o.order_id = %s AND NOT o.cancelled",
                            (order_id,)).fetchone()
        return Order(**row) if row else None

    def exists(self, order_id: str) -> bool:
        with self.pool.connection() as c:
            return c.execute("SELECT 1 FROM orders WHERE order_id = %s", (order_id,)).fetchone() is not None

    def iter_pages(self, created_from: datetime, created_to: datetime, page_size: int = 500,
                   warehouse_id: str | None = None) -> Iterator[list[Order]]:
        """Keyset pagination on (created_at, order_id): each page is one indexed range read, no OFFSET."""
        after: tuple[datetime, str] | None = None
        while True:
            params: list = [created_from, created_to]
            where = "NOT o.cancelled AND o.created_at >= %s AND o.created_at < %s"
            if warehouse_id:
                where += " AND o.warehouse_id = %s"
                params.append(warehouse_id)
            if after:
                where += " AND (o.created_at, o.order_id) > (%s, %s)"
                params.extend(after)
            params.append(page_size)
            with self.pool.connection() as c:
                rows = c.execute(f"SELECT {ORDER_COLS} FROM orders o WHERE {where} "
                                 "ORDER BY o.created_at, o.order_id LIMIT %s", params).fetchall()
            if not rows:
                return
            yield [Order(**r) for r in rows]
            if len(rows) < page_size:
                return
            after = (rows[-1]["created_at"], rows[-1]["order_id"])
