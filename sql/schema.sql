-- Relational side of OrderTrail (RDS PostgreSQL): who ordered what, from where, and what was promised.
CREATE TABLE IF NOT EXISTS warehouses (
    warehouse_id  TEXT PRIMARY KEY,
    city          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS carriers (
    carrier_id    TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    sla_hours     INT  NOT NULL CHECK (sla_hours > 0)      -- promised door-to-door time
);

CREATE TABLE IF NOT EXISTS orders (
    order_id      TEXT PRIMARY KEY,
    customer_id   TEXT        NOT NULL,
    warehouse_id  TEXT        NOT NULL REFERENCES warehouses,
    carrier_id    TEXT        NOT NULL REFERENCES carriers,
    amount_paise  BIGINT      NOT NULL CHECK (amount_paise >= 0),
    created_at    TIMESTAMPTZ NOT NULL,
    promised_by   TIMESTAMPTZ NOT NULL,
    cancelled     BOOLEAN     NOT NULL DEFAULT FALSE,
    CHECK (promised_by > created_at)
);

-- The SLA scan reads orders by creation window, oldest first, with keyset pagination.
CREATE INDEX IF NOT EXISTS orders_created_idx ON orders (created_at, order_id) WHERE NOT cancelled;
CREATE INDEX IF NOT EXISTS orders_warehouse_idx ON orders (warehouse_id, created_at);
