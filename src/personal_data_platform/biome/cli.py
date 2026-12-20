"""Command registration and diagnostics for local Screen Time collection."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from personal_data_platform.config import ConfigurationError

from .config import CollectorSettings, read_pseudonym_key, read_warehouse_config
from .raw import build_device_key
from .source import ScreenTimeSource


def configure(parser: argparse.ArgumentParser, source: ScreenTimeSource) -> None:
    commands = parser.add_subparsers(dest="source_command", required=True)
    devices = commands.add_parser("devices", help="list pseudonymized Screen Time devices")
    devices.set_defaults(run=lambda _: _run_devices(source))
    doctor = commands.add_parser("doctor", help="diagnose collector configuration and access")
    doctor.set_defaults(run=lambda _: _run_doctor(source))
    source.add_extra_commands(commands)

    collect = commands.add_parser("collect", help="collect Screen Time segments")
    collect.set_defaults(run=lambda args: _run_collect(source, watch=args.watch))
    collection_mode = collect.add_mutually_exclusive_group(required=True)
    collection_mode.add_argument(
        "--once",
        action="store_true",
        help="perform one complete scan and exit",
    )
    collection_mode.add_argument(
        "--watch",
        action="store_true",
        help="repeat complete scans at the configured interval",
    )

    launch_agent = commands.add_parser(
        "launch-agent",
        help="write an unloaded macOS LaunchAgent plist",
    )
    launch_agent.set_defaults(run=lambda args: _write_launch_agent(source, args))
    launch_agent.add_argument("--output", required=True, type=Path)
    launch_agent.add_argument("--project-root", default=Path.cwd(), type=Path)
    launch_agent.add_argument(
        "--python-executable",
        default=Path(sys.executable),
        type=Path,
    )
    launch_agent.add_argument("--log-directory", type=Path)


def _run_collect(source: ScreenTimeSource, *, watch: bool) -> int:
    from .runtime import run_collector

    return run_collector(source, watch=watch)


def _run_devices(source: ScreenTimeSource) -> int:
    pseudonym_key = read_pseudonym_key(source)
    settings = CollectorSettings.from_env(source, require_devices=False)
    segments = source.segment_source(settings.sync_db_path, settings.segment_directory)
    for device in segments.list_devices():
        device_key = build_device_key(pseudonym_key, device.identifier)
        print(
            json.dumps(
                {
                    "device_key": device_key,
                    "platform": segments.platform,
                    "name": device.name,
                    "model": device.model,
                    "allowed": device_key in settings.device_keys,
                    "stream_directory_exists": segments.device_directory(device).is_dir(),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    return 0


def _run_doctor(source: ScreenTimeSource) -> int:
    checks: list[tuple[str, bool, str]] = []
    try:
        pseudonym_key = read_pseudonym_key(source)
        settings = CollectorSettings.from_env(source, require_devices=False)
    except ConfigurationError as error:
        _print_check("collector secret", False, str(error))
        return 1

    segments = source.segment_source(settings.sync_db_path, settings.segment_directory)
    try:
        selected = [
            device
            for device in segments.list_devices()
            if build_device_key(pseudonym_key, device.identifier) in settings.device_keys
        ]
        checks.append(
            ("configured devices", bool(selected), f"discovered matches: {len(selected)}")
        )
        checks.append(
            (
                segments.segment_stream,
                bool(selected)
                and all(segments.device_directory(device).is_dir() for device in selected),
                "segment directories",
            )
        )
    except Exception as error:
        checks.append(("Biome discovery", False, str(error)))
    state_parent = _nearest_existing_parent(settings.state_db_path.parent)
    checks.append(
        (
            "collector state",
            os.access(state_parent, os.W_OK),
            f"state directory: {settings.state_db_path.parent}",
        )
    )
    try:
        read_warehouse_config(source)
    except ConfigurationError as error:
        checks.append(("MotherDuck configuration", False, str(error)))
    else:
        checks.append(
            (
                "MotherDuck configuration",
                True,
                "dedicated collector token loaded; connection is verified by collect --once",
            )
        )

    for label, ok, detail in checks:
        _print_check(label, ok, detail)
    return 0 if all(ok for _, ok, _ in checks) else 1


def _write_launch_agent(source: ScreenTimeSource, args: argparse.Namespace) -> int:
    from .launchd import LaunchAgentSettings, write_launch_agent

    settings = LaunchAgentSettings.from_env(
        source,
        project_root=args.project_root,
        python_executable=args.python_executable,
        log_directory=args.log_directory,
    )
    print(write_launch_agent(settings, args.output))
    return 0


def _nearest_existing_parent(path: Path) -> Path:
    candidate = path
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate


def _print_check(label: str, ok: bool, detail: str) -> None:
    status = "ok" if ok else "error"
    print(f"{status}\t{label}\t{detail}")
