from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator


class EventType(str, Enum):
    PICKED = "PICKED"
    SHIPPED = "SHIPPED"
    IN_TRANSIT = "IN_TRANSIT"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    EXCEPTION = "EXCEPTION"      # carrier reported a problem (address not found, damaged ...)
    RETURNED = "RETURNED"


# Normal forward order of a shipment. EXCEPTION can happen at any point; RETURNED ends the trail.
STAGE = {
    EventType.PICKED: 1,
    EventType.SHIPPED: 2,
    EventType.IN_TRANSIT: 3,
    EventType.OUT_FOR_DELIVERY: 4,
    EventType.DELIVERED: 5,
}


class SlaStatus(str, Enum):
    DELIVERED_ON_TIME = "delivered_on_time"
    DELIVERED_LATE = "delivered_late"
    ON_TRACK = "on_track"
    AT_RISK = "at_risk"
    BREACHED = "breached"          # promise passed and still not delivered
    STUCK = "stuck"                # no tracking update for too long
    NOT_SHIPPED = "not_shipped"    # order exists in RDS, no tracking at all yet
    RETURNED = "returned"


class Order(BaseModel):
    """A row from RDS (orders joined with carriers)."""
    order_id: str
    customer_id: str
    warehouse_id: str
    carrier_id: str
    amount_paise: int
    created_at: datetime
    promised_by: datetime


class TrackingEvent(BaseModel):
    """A tracking event as carriers post it. Stored in DynamoDB."""
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    order_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    type: EventType
    at: datetime
    location: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("at")
    @classmethod
    def must_have_timezone(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("timestamp must include a timezone offset")
        return v


class Issue(str, Enum):
    OUT_OF_ORDER = "out_of_order"          # e.g. DELIVERED arrives before SHIPPED
    EVENT_BEFORE_ORDER = "event_before_order"
    CARRIER_EXCEPTION = "carrier_exception"


class OrderSla(BaseModel):
    order_id: str
    warehouse_id: str
    carrier_id: str
    status: SlaStatus
    promised_by: datetime
    last_event: EventType | None = None
    last_event_at: datetime | None = None
    delivered_at: datetime | None = None
    hours_late: float | None = None
    issues: list[Issue] = []
