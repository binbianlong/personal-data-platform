"""Webhook and synchronization commands."""

from __future__ import annotations

import argparse
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .models import DATA_TYPES, parse_time


def configure(parser: argparse.ArgumentParser) -> None:
    parser.set_defaults(run=run)
    commands = parser.add_subparsers(dest="fitbit_command", required=True)
    sync = commands.add_parser(
        "sync", help="repair a half-open physical range; dates use Asia/Tokyo"
    )
    sync.add_argument("--from", dest="start", required=True)
    sync.add_argument("--to", dest="end", required=True)
    sync.add_argument("--data-type", action="append", choices=DATA_TYPES)
    sync.add_argument(
        "--fill-missing-only",
        action="store_true",
        help="only add missing zero steps/distance intervals or classify matching sleep records",
    )
    commands.add_parser("serve", help="start the webhook notification receiver")
    commands.add_parser("serve-worker", help="drain queued Pub/Sub notifications")


def _physical(value: str) -> datetime:
    if len(value) == 10:
        return datetime.combine(
            date.fromisoformat(value), datetime.min.time(), ZoneInfo("Asia/Tokyo")
        )
    return parse_time(value)


def run(args: argparse.Namespace) -> int:
    command = args.fitbit_command
    from .runtime import run_serve_from_env, run_sync_from_env

    if command == "serve-worker":
        from .runtime import run_worker_from_env

        return run_worker_from_env()
    if command == "serve":
        return run_serve_from_env()
    if command == "sync":
        return run_sync_from_env(
            start=_physical(args.start),
            end=_physical(args.end),
            data_types=tuple(args.data_type or DATA_TYPES),
            fill_missing_only=args.fill_missing_only,
        )
    raise ValueError("unsupported Fitbit command")
