import logging

import pytest

from personal_data_platform.logging_config import PACKAGE_LOGGER, JSONFormatter


@pytest.fixture(autouse=True)
def isolated_package_logger():
    """Undo the CLI's package logging setup so caplog and later tests see default propagation."""
    logger = logging.getLogger(PACKAGE_LOGGER)
    previous = (logger.level, logger.propagate, logger.handlers[:])
    yield
    for handler in logger.handlers[:]:
        if handler not in previous[2]:
            logger.removeHandler(handler)
            handler.close()
    logger.setLevel(previous[0])
    logger.propagate = previous[1]


@pytest.fixture
def production_log_text(caplog):
    """Render captured records exactly as the production JSON handler writes them."""

    def render() -> str:
        formatter = JSONFormatter()
        return "\n".join(formatter.format(record) for record in caplog.records)

    return render
