from datetime import datetime

import pytest
from pydantic import ValidationError

from ordertrail.models import TrackingEvent

OK = {"event_id": "E1", "order_id": "ORD-1", "type": "SHIPPED", "at": "2026-12-10T10:00:00+05:30"}


def test_valid_event_parses():
    e = TrackingEvent(**OK)
    assert e.at.utcoffset().total_seconds() == 19800


@pytest.mark.parametrize("change", [
    {"at": "2026-12-10T10:00:00"},            # no timezone
    {"type": "TELEPORTED"},                    # unknown event type
    {"event_id": "a b"},                       # spaces would break the DynamoDB sort key format
    {"order_id": "ORD#1"},                     # '#' is the key separator
    {"event_id": "x" * 65},
    {"note": "n" * 501},
    {"admin": True},                           # unknown fields are rejected
])
def test_bad_events_rejected(change):
    with pytest.raises(ValidationError):
        TrackingEvent(**(OK | change))


def test_naive_datetime_object_rejected():
    with pytest.raises(ValidationError):
        TrackingEvent(**(OK | {"at": datetime(2026, 12, 10, 10)}))
