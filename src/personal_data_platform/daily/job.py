"""Run and monitor the daily data job."""

from __future__ import annotations

import logging
import os
import time
import uuid
from datetime import UTC, datetime, timedelta

from personal_data_platform import profile_steps
from personal_data_platform.loader.deadline import interrupt_after
from personal_data_platform.sources.contracts import DailyRun
from personal_data_platform.sources.registry import registered_sources
from personal_data_platform.storage.factory import WarehouseConfig, open_warehouse
from personal_data_platform.storage.warehouse import Warehouse

from .heartbeat import daily_heartbeat_urls, publish_http_heartbeat

DAILY_JOB_NAME = "daily-reconciliation"
LOGGER = logging.getLogger(__name__)


def run_daily_from_env() -> int:
    from personal_data_platform.network_diagnostics import network_run

    with network_run("daily"):
        return _run_daily()


def check_required_relations(
    warehouse: Warehouse, required_relations: tuple[str, ...]
) -> tuple[list[str], list[str]]:
    """Return the relations that are missing and those that cannot be queried."""
    available = warehouse.relation_names()
    missing = sorted(set(required_relations) - available)
    failed = []
    for relation in required_relations:
        if relation in available:
            try:
                warehouse.check_relation(relation)
            except Exception:
                LOGGER.exception("required relation query failed: %s", relation)
                failed.append(relation)
    return missing, failed


def _run_daily() -> int:
    from zoneinfo import ZoneInfo

    from personal_data_platform.network_diagnostics import network_phase

    run_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    target_date = now.astimezone(ZoneInfo("Asia/Tokyo")).date() - timedelta(days=1)
    deadline = time.monotonic() + 100 * 60
    warehouse = None
    deferred = False
    timer = None
    stage, status = "startup", "failed"
    details: dict[str, object] = {
        "run_id": run_id,
        "target_date": target_date.isoformat(),
        "started_at": now.isoformat(),
        "completed_at": None,
        "failed_stage": None,
    }

    def record_failure(message: str) -> None:
        LOGGER.error("daily stage failed: %s (%s)", stage, message)
        details["failed_stage"] = details["failed_stage"] or stage

    def event(value: str) -> None:
        # Execution history must survive filters for ordinary diagnostic logs.
        execution_logger = logging.getLogger(__name__ + ".execution")
        execution_logger.setLevel(logging.INFO)
        execution_logger.log(
            logging.ERROR if value == "failed" else logging.INFO,
            "daily reconciliation %s",
            value,
            extra={
                "event": "reconciliation",
                "status": value,
                "job_name": DAILY_JOB_NAME,
                "summary": details.copy(),
            },
        )

    try:
        event("running")
        urls = daily_heartbeat_urls()
        config = WarehouseConfig.from_env()
        warehouse = open_warehouse(config)
        run = DailyRun(run_id=run_id, now=now, warehouse=warehouse, deadline=deadline)
        stage = "migration"
        warehouse.migrate()
        timer = interrupt_after(warehouse, run.remaining_seconds())
        for source in registered_sources():
            stage = source.source_id
            run.remaining_seconds()  # No time or no usable connection ends the run here.
            with network_phase("daily_" + source.source_id):
                result = source.run_daily(run)
                details[source.source_id] = outcome = dict(result.details)
                deferred = deferred or result.status == "deferred"
                if result.status == "failed":
                    record_failure("source reported a failure")
                if source.required_relations:
                    missing, failed = check_required_relations(warehouse, source.required_relations)
                    outcome["missing_relations"] = missing
                    outcome["failed_relation_queries"] = failed
                    if missing or failed:
                        record_failure("required relation validation failed")
        if details["failed_stage"] is not None:
            return 1
        if deferred:
            status = "deferred"
        else:
            stage = "heartbeat"
            run.remaining_seconds()
            publish_http_heartbeat(
                urls["daily"],
                {
                    "run_id": run_id,
                    "completed_at": datetime.now(UTC).isoformat(),
                    "job_name": DAILY_JOB_NAME,
                    "status": "succeeded",
                    "monitor": "daily",
                },
            )
            status = "succeeded"
            if bucket := os.environ.get("PDP_PROFILE_BUCKET"):
                # The profile image is decorative; its failure must not fail ingestion monitoring.
                try:
                    with network_phase("daily_steps_heatmap"):
                        profile_steps.publish(
                            warehouse, target_date, bucket, timeout=run.remaining_seconds()
                        )
                    details["steps_heatmap"] = "published"
                except Exception:
                    LOGGER.exception("daily steps heatmap publish failed")
                    details["steps_heatmap"] = "failed"
    except Exception:
        LOGGER.exception("daily stage failed: %s", stage)
        details["failed_stage"] = details["failed_stage"] or stage
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
        if warehouse is not None:
            try:
                warehouse.close()
            except Exception:
                status = "failed"
                details["failed_stage"] = details["failed_stage"] or "close"
                LOGGER.exception("daily warehouse close failed")
        details["completed_at"] = datetime.now(UTC).isoformat()
        event(status)
    return 0 if status in {"succeeded", "deferred"} else 1
