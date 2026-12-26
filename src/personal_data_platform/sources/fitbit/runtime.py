"""Compose the Fitbit receiver, worker and explicit range acquisition."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4
from zoneinfo import ZoneInfo

import uvicorn

from personal_data_platform.config import secret_config
from personal_data_platform.sources.contracts import DailyResult, DailyRun
from personal_data_platform.storage.factory import open_warehouse
from personal_data_platform.storage.warehouse import Warehouse

from .api import HealthClient
from .lease import FitbitLeaseBusy, fitbit_sync_lease
from .models import DATA_TYPES, DATE_TYPES, FILL_MISSING_TYPES, Window, date_cursor
from .oauth import GoogleOAuth
from .service import create_pubsub_app, create_worker_app
from .signatures import TinkSignatures
from .webhook import GoogleHealthAuthenticator

if TYPE_CHECKING:
    from .acquisition import AcquisitionRunner, AcquisitionSummary
LOGGER = logging.getLogger(__name__)
DAILY_REPAIR_DAYS = 2


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


def enabled(name: str) -> bool:
    value = os.environ.get(name, "false").lower()
    if value not in ("true", "false"):
        raise ValueError(f"{name} must be true or false")
    return value == "true"


def _warehouse() -> Warehouse:
    return open_warehouse()


def _acquisition_runner() -> AcquisitionRunner:
    from .acquisition import AcquisitionRunner

    oauth = GoogleOAuth.from_env()
    return AcquisitionRunner(
        client=HealthClient(access_token=oauth),
        warehouse_factory=_warehouse,
        subject_key=required("PDP_FITBIT_SUBJECT_KEY"),
        paused=enabled("PDP_FITBIT_PROCESSING_PAUSED"),
    )


def run_worker_from_env() -> int:
    from google.cloud import pubsub_v1

    from .batch import NotificationDrainer
    from .notifications import ENDPOINT

    runner = _acquisition_runner()
    subscription = required("PDP_FITBIT_PUBSUB_SUBSCRIPTION")
    subscriber = pubsub_v1.SubscriberClient(client_options={"api_endpoint": ENDPOINT})
    app = create_worker_app(
        drainer=NotificationDrainer(
            runner=runner, subscriber=subscriber, subscription=subscription
        ),
    )
    try:
        uvicorn.run(
            app,
            host="0.0.0.0",
            port=int(os.environ.get("PORT", "8080")),
            log_level="info",
            access_log=False,
        )
    finally:
        subscriber.close()
    return 0


def run_serve_from_env() -> int:
    from .notifications import PubSubNotifications

    config = secret_config("PDP_FITBIT_WEBHOOK_CONFIG", ("authorization", "health_user_id"))
    app = create_pubsub_app(
        authenticator=GoogleHealthAuthenticator(
            authorization=config["authorization"],
            health_user_id=config["health_user_id"],
            subject_key=required("PDP_FITBIT_SUBJECT_KEY"),
            signatures=TinkSignatures(),
        ),
        notifications=PubSubNotifications.from_env(),
    )
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        log_level="info",
        access_log=False,
    )
    return 0


def sync_windows(start: datetime, end: datetime, data_types: tuple[str, ...]) -> tuple[Window, ...]:
    windows = []
    for kind in data_types:
        if kind in DATE_TYPES:
            first = start.astimezone(ZoneInfo("Asia/Tokyo")).date()
            last = end.astimezone(ZoneInfo("Asia/Tokyo"))
            stop = date_cursor(last.date())
            if last.time().isoformat() != "00:00:00":
                stop += timedelta(days=1)
            windows.append(Window(kind, date_cursor(first), stop))
        else:
            windows.append(Window(kind, start, end))
    return tuple(windows)


def run_sync_from_env(
    *,
    start: datetime,
    end: datetime,
    data_types: tuple[str, ...] = DATA_TYPES,
    fill_missing_only: bool = False,
) -> int:
    """Acquire an explicit range; progress lives in committed ranges and coverage."""
    if start.tzinfo is None or end.tzinfo is None or start >= end or not data_types:
        raise ValueError("sync needs an increasing timezone-aware range and data types")
    if fill_missing_only and any(kind not in FILL_MISSING_TYPES for kind in data_types):
        raise ValueError("--fill-missing-only requires --data-type steps, distance or sleep")
    warehouse = _warehouse()
    owner = str(uuid4())
    try:
        warehouse.migrate()
        with fitbit_sync_lease(warehouse, owner):
            result = _acquisition_runner().run_windows(
                sync_windows(start, end, data_types),
                warehouse=warehouse,
                lease_owner=owner,
                timeout_seconds=50 * 60,
                fill_missing_only=fill_missing_only,
            )
        payload = json.loads(json.dumps(asdict(result), default=str))
        if payload["first_incomplete"] is not None:
            payload["first_incomplete"].pop("time_basis", None)
        print(json.dumps(payload, sort_keys=True))
        return int(not result.ok)
    finally:
        warehouse.close()


def run_daily(run: DailyRun) -> DailyResult:
    """Repair recent days, leaving them to the current owner while the lease is busy."""
    try:
        with fitbit_sync_lease(run.warehouse, run.run_id):
            repair = run_daily_repair(
                now=run.now,
                warehouse=run.warehouse,
                lease_owner=run.run_id,
                timeout_seconds=run.remaining_seconds(),
            )
    except FitbitLeaseBusy:
        return DailyResult("deferred", {"status": "deferred", "reason": "lease_busy"})
    return DailyResult(
        "succeeded" if repair.ok else "failed",
        json.loads(json.dumps(asdict(repair), default=str)),
    )


def run_daily_repair(
    *, now: datetime, warehouse: Warehouse, lease_owner: str, timeout_seconds: int
) -> AcquisitionSummary:
    """Verify the latest two completed Tokyo days; older gaps need explicit sync."""
    from .acquisition import AcquisitionSummary

    if now.tzinfo is None:
        raise ValueError("daily repair time must be timezone-aware")
    if enabled("PDP_FITBIT_PROCESSING_PAUSED"):
        return AcquisitionSummary(deferred_scopes=1)
    stop = _tokyo_start(now.astimezone(ZoneInfo("Asia/Tokyo")).date())
    return _acquisition_runner().run_windows(
        sync_windows(stop - timedelta(days=DAILY_REPAIR_DAYS), stop, DATA_TYPES),
        warehouse=warehouse,
        lease_owner=lease_owner,
        timeout_seconds=timeout_seconds,
    )


def _tokyo_start(day: date) -> datetime:
    return datetime.combine(day, time(), ZoneInfo("Asia/Tokyo"))
