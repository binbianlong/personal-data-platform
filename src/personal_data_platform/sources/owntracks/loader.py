"""Explicitly load or reprocess stored OwnTracks Raw."""

from __future__ import annotations

import logging

from personal_data_platform.loader.job import run_loader
from personal_data_platform.storage.factory import open_warehouse

from .adapter import OwnTracksSource

LOGGER = logging.getLogger(__name__)


def run_loader_from_env(*, prefix: str | None = None, reprocess: bool = False) -> int:
    source = OwnTracksSource()
    warehouse = open_warehouse()
    try:
        warehouse.migrate()
        summary = run_loader(
            source.repository_from_env(),
            warehouse,
            source=source,
            prefix=prefix,
            reprocess=reprocess,
        )
        LOGGER.info(
            "loader complete source=%s stream=%s discovered=%d skipped=%d "
            "succeeded=%d failed=%d records=%d",
            source.source_id,
            source.stream,
            summary.discovered,
            summary.skipped,
            summary.succeeded,
            summary.failed,
            summary.records,
        )
        return 0 if summary.ok else 1
    finally:
        warehouse.close()
