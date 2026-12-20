"""Every data source the platform runs; connecting a new one means adding its class here."""

from __future__ import annotations

from collections.abc import Callable

from .contracts import Source
from .fitbit.adapter import FitbitSource
from .iphone_screen_time.adapter import IPhoneScreenTimeSource
from .mac_screen_time.adapter import MacScreenTimeSource
from .owntracks.adapter import OwnTracksSource

# The daily job runs the sources in this order.
_SOURCES: tuple[Callable[[], Source], ...] = (
    FitbitSource,
    OwnTracksSource,
    IPhoneScreenTimeSource,
    MacScreenTimeSource,
)


def registered_sources() -> tuple[Source, ...]:
    return tuple(source() for source in _SOURCES)


def get_source(source_id: str, stream: str | None = None) -> Source:
    source = next((value for value in registered_sources() if value.source_id == source_id), None)
    if source is None:
        raise ValueError(f"unsupported source: {source_id}")
    if stream not in (None, source.stream):
        raise ValueError(f"unsupported stream for source {source_id!r}: {stream}")
    return source


def get_dbt_selector(source_id: str | None, stream: str | None) -> str:
    if source_id is None:
        raise ValueError("--stream requires --source")
    return get_source(source_id, stream).dbt_selector
