"""Generate a secret-free macOS LaunchAgent for one Screen Time collector."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from personal_data_platform.config import ConfigurationError

from .config import DEFAULT_POLL_SECONDS, CollectorSettings
from .source import ScreenTimeSource

_DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


@dataclass(frozen=True, slots=True)
class LaunchAgentSettings:
    """Non-secret values embedded in the per-user LaunchAgent plist."""

    command: str
    python_executable: Path
    project_root: Path
    log_directory: Path
    environment: Mapping[str, str]

    @classmethod
    def from_env(
        cls,
        source: ScreenTimeSource,
        *,
        project_root: Path,
        python_executable: Path | None = None,
        log_directory: Path | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> LaunchAgentSettings:
        values = os.environ if environ is None else environ
        executable = (python_executable or Path(sys.executable)).expanduser().absolute()
        root = project_root.expanduser().resolve()
        logs = log_directory or Path.home() / "Library/Logs/personal-data-platform"

        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ConfigurationError(f"Python executable is not runnable: {executable}")
        if not (root / "pyproject.toml").is_file():
            raise ConfigurationError(f"project root does not contain pyproject.toml: {root}")
        _validate_python_runtime(executable, root)

        database = values.get("MOTHERDUCK_DATABASE", "").strip()
        if not database:
            raise ConfigurationError("MOTHERDUCK_DATABASE is required")
        collector = CollectorSettings.from_env(source, values)
        prefix = source.env_prefix
        return cls(
            command=source.command,
            python_executable=executable,
            project_root=root,
            log_directory=logs.expanduser().resolve(),
            environment={
                "MOTHERDUCK_DATABASE": database,
                "PATH": _DEFAULT_PATH,
                "PYTHONUNBUFFERED": "1",
                prefix + "SYNC_DB_PATH": str(collector.sync_db_path.resolve()),
                prefix + source.directory_setting: str(collector.segment_directory.resolve()),
                prefix + "STATE_DB_PATH": str(collector.state_db_path.resolve()),
                prefix + source.device_setting: ",".join(sorted(collector.device_keys)),
                prefix + "POLL_SECONDS": values.get(
                    prefix + "POLL_SECONDS", DEFAULT_POLL_SECONDS
                ).strip(),
            },
        )


def build_launch_agent(settings: LaunchAgentSettings) -> bytes:
    """Serialize the collector LaunchAgent without embedding Keychain secrets."""
    name = f"{settings.command}-collector"
    payload = {
        "EnvironmentVariables": dict(settings.environment),
        "KeepAlive": True,
        "Label": f"com.personal-data-platform.{name}",
        "ProcessType": "Background",
        "ProgramArguments": [
            str(settings.python_executable),
            "-m",
            "personal_data_platform.entrypoint",
            settings.command,
            "collect",
            "--watch",
        ],
        "RunAtLoad": True,
        "StandardErrorPath": str(settings.log_directory / f"{name}.stderr.log"),
        "StandardOutPath": str(settings.log_directory / f"{name}.stdout.log"),
        "ThrottleInterval": 30,
        "Umask": 0o077,
        "WorkingDirectory": str(settings.project_root),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def write_launch_agent(settings: LaunchAgentSettings, output_path: Path) -> Path:
    """Atomically write a mode-0600 plist and create its private log directory."""

    destination = output_path.expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    settings.log_directory.mkdir(parents=True, exist_ok=True)
    os.chmod(settings.log_directory, 0o700)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=destination.parent,
        prefix=f".{destination.name}.",
    )
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as temporary:
            descriptor = -1
            temporary.write(build_launch_agent(settings))
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, destination)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary_path.unlink(missing_ok=True)
    return destination


def _validate_python_runtime(executable: Path, project_root: Path) -> None:
    try:
        subprocess.run(
            [
                str(executable),
                "-I",
                "-c",
                "import personal_data_platform.entrypoint",
            ],
            cwd=project_root,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        raise ConfigurationError(
            f"Python executable cannot import personal_data_platform.entrypoint: {executable}"
        ) from error
