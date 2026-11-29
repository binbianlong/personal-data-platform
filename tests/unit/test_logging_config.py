import json
import logging

import pytest

from personal_data_platform.logging_config import (
    configure_logging,
    format_exception_without_message,
)


def _raise_chain() -> None:
    try:
        {}["private-key"]
    except KeyError as error:
        raise RuntimeError("private message") from error


def test_exception_keeps_chain_types_and_locations_without_messages() -> None:
    with pytest.raises(RuntimeError) as caught:
        _raise_chain()

    rendered = format_exception_without_message(caught.value)

    assert "private" not in rendered
    lines = rendered.splitlines()
    assert lines[-1] == "RuntimeError"
    assert "KeyError" in lines
    assert "The above exception was the direct cause of the following exception:" in rendered
    assert rendered.index("KeyError") < rendered.index("RuntimeError")
    assert any(line.endswith("in _raise_chain") for line in lines)
    # Third-party and test files keep only their file name; package files keep their module path.
    assert '"test_logging_config.py"' in rendered


def test_implicit_context_and_package_paths_are_rendered() -> None:
    from personal_data_platform.sources.registry import get_source

    try:
        try:
            get_source("unregistered")
        except ValueError:
            raise TimeoutError from None
    except TimeoutError as suppressed:
        assert format_exception_without_message(suppressed).endswith("TimeoutError")
        assert "ValueError" not in format_exception_without_message(suppressed)

    try:
        try:
            get_source("unregistered")
        except ValueError:
            raise TimeoutError
    except TimeoutError as chained:
        rendered = format_exception_without_message(chained)
    assert "During handling of the above exception" in rendered
    assert '"personal_data_platform/sources/registry.py"' in rendered
    assert "unregistered" not in rendered


def test_package_configuration_covers_modules_outside_the_entrypoint_namespace(capsys) -> None:
    configure_logging()
    try:
        _raise_chain()
    except RuntimeError:
        logging.getLogger("personal_data_platform.loader.job").exception(
            "failed to load raw object %s", "raw/key"
        )
    logging.getLogger("personal_data_platform.sources.owntracks.service").info("received")

    entries = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [(entry["severity"], entry["logger"]) for entry in entries] == [
        ("ERROR", "personal_data_platform.loader.job"),
        ("INFO", "personal_data_platform.sources.owntracks.service"),
    ]
    assert entries[0]["message"] == "failed to load raw object raw/key"
    assert entries[0]["exception"].endswith("RuntimeError")
    assert "private" not in entries[0]["exception"]
