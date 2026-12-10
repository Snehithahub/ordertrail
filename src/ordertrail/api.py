"""HTTP API. Runs as a container on EC2 instances in an Auto Scaling group behind an Application Load Balancer.

/health is what the load balancer checks: it only says the process is up. It deliberately does NOT check
RDS or DynamoDB, otherwise a short database blip would mark every instance unhealthy and the Auto Scaling
group would start replacing healthy machines. /ready checks both stores, for humans and deploy scripts.
"""
from __future__ import annotations

import hmac
import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError, model_validator

from .config import Settings, get_settings
from .ddb_repo import ConflictingEvent, DuplicateEvent, EventRepo
from .models import TrackingEvent
from .rds_repo import OrderRepo
from .scan import run_scan
from .sla import evaluate, summarise

log = logging.getLogger("ordertrail.api")
MAX_WINDOW_DAYS = 31


class ScanRequest(BaseModel):
    created_from: datetime
    created_to: datetime
    warehouse_id: str | None = None
    write_alerts: bool = True

    @model_validator(mode="after")
    def check_window(self):
        for v in (self.created_from, self.created_to):
            if v.tzinfo is None:
                raise ValueError("timestamps must include a timezone offset")
        if self.created_to <= self.created_from:
            raise ValueError("created_to must be after created_from")
        if self.created_to - self.created_from > timedelta(days=MAX_WINDOW_DAYS):
            raise ValueError(f"window can be at most {MAX_WINDOW_DAYS} days")
        return self


def create_app(orders: OrderRepo | None = None, events: EventRepo | None = None,
               settings: Settings | None = None, api_key: str | None = None) -> FastAPI:
    s = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.orders = orders or OrderRepo.from_settings(s)
        app.state.events = events or EventRepo.from_settings(s)
        yield
        if orders is None:
            app.state.orders.close()

    app = FastAPI(title="OrderTrail", version="0.1.0", lifespan=lifespan)

    @app.middleware("http")
    async def request_log(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        t0 = time.perf_counter()
        response = await call_next(request)
        response.headers["x-request-id"] = rid
        log.info("rid=%s %s %s %s %.1fms", rid, request.method, request.url.path, response.status_code,
                 (time.perf_counter() - t0) * 1000)
        return response

    def require_key(x_api_key: str | None = Header(default=None)):
        if api_key and not (x_api_key and hmac.compare_digest(x_api_key, api_key)):
            raise HTTPException(401, "missing or wrong X-API-Key")

    def repos(request: Request) -> tuple[OrderRepo, EventRepo]:
        return request.app.state.orders, request.app.state.events

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/ready")
    def ready(r=Depends(repos)):
        checks = {}
        for name, fn in (("rds", r[0].ping), ("dynamodb", r[1].ping)):
            try:
                checks[name] = "ok" if fn() else "down"
            except Exception as e:  # noqa: BLE001 - report, don't crash
                checks[name] = f"down: {type(e).__name__}"
        ok = all(v == "ok" for v in checks.values())
        return JSONResponse({"status": "ok" if ok else "degraded", "checks": checks}, status_code=200 if ok else 503)

    @app.post("/events", status_code=201, dependencies=[Depends(require_key)])
    def post_event(e: TrackingEvent, response: Response, r=Depends(repos)):
        # Cross-store integrity: a tracking event must belong to an order that exists in RDS.
        if not r[0].exists(e.order_id):
            raise HTTPException(404, f"unknown order {e.order_id}")
        try:
            r[1].put_event(e)
        except DuplicateEvent:
            response.status_code = 200
            return {"status": "duplicate", "event_id": e.event_id}
        except ConflictingEvent:
            raise HTTPException(409, f"event {e.event_id} already stored with different content") from None
        return {"status": "created", "event_id": e.event_id}

    @app.get("/orders/{order_id}")
    def get_order(order_id: str, r=Depends(repos)):
        order = r[0].get(order_id)
        if not order:
            raise HTTPException(404, "order not found")
        evs = sorted(r[1].events_for(order_id), key=lambda e: e.at)
        sla = evaluate(order, evs, datetime.now(timezone.utc), stuck_after_hours=s.stuck_after_hours,
                       at_risk_ratio=s.at_risk_ratio)
        return {"order": order, "events": evs, "sla": sla}

    @app.post("/scans", dependencies=[Depends(require_key)])
    def post_scan(req: ScanRequest, r=Depends(repos)):
        return run_scan(r[0], r[1], s, req.created_from, req.created_to, warehouse_id=req.warehouse_id,
                        write_alerts=req.write_alerts)

    @app.get("/alerts")
    def get_alerts(day: date | None = None, r=Depends(repos)):
        day = day or datetime.now(timezone.utc).date()
        items = r[1].alerts_for(day)
        return {"day": day.isoformat(), "count": len(items),
                "alerts": [{k: v for k, v in it.items() if k not in ("pk", "expires_at")} for it in items]}

    @app.get("/reports/sla")
    def report(created_from: datetime, created_to: datetime,
               group_by: Literal["warehouse_id", "carrier_id"] = "warehouse_id", r=Depends(repos)):
        try:
            req = ScanRequest(created_from=created_from, created_to=created_to, write_alerts=False)
        except ValidationError as e:
            raise HTTPException(422, e.errors(include_url=False, include_context=False, include_input=False)) from None
        now = datetime.now(timezone.utc)
        results = []
        for page in r[0].iter_pages(req.created_from, req.created_to, s.scan_page_size):
            evs = r[1].events_for_many([o.order_id for o in page])
            results.extend(evaluate(o, evs[o.order_id], now, stuck_after_hours=s.stuck_after_hours,
                                    at_risk_ratio=s.at_risk_ratio) for o in page)
        return {"group_by": group_by, "rows": summarise(results, group_by)}

    return app


def app_factory() -> FastAPI:  # uvicorn --factory ordertrail.api:app_factory
    import os
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return create_app(api_key=os.environ.get("OT_API_KEY"))
