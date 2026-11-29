"""Regional Pub/Sub delivery boundary for validated acquisition notifications."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from datetime import timedelta
from typing import Protocol, cast

from google.cloud import pubsub_v1

from .models import (
    AcquisitionMode,
    Notification,
    TimeBasis,
    Window,
    minute_envelope,
    object_dict,
    parse_time,
    string,
)

ENDPOINT = "pubsub.us-west1.rep.googleapis.com"


class PublishResult(Protocol):
    def result(self, *, timeout: float) -> str: ...


class Publisher(Protocol):
    def publish(self, topic: str, data: bytes) -> PublishResult: ...


def decode_notification(payload: bytes) -> Notification:
    if len(payload) > 1024 * 1024:
        raise ValueError("notification exceeds size limit")
    data = object_dict(json.loads(payload))
    version = data.get("schema_version")
    if type(version) is not int or version not in (1, 2):
        raise ValueError("unsupported notification schema")
    mode = cast(AcquisitionMode, string(data.get("acquisition_mode", "legacy")))
    if (version == 1 and mode == "bounded_steps") or (version == 2 and mode != "bounded_steps"):
        raise ValueError("acquisition mode does not match schema")
    windows = data["windows"]
    if not isinstance(windows, list) or len(windows) != 1:
        raise ValueError("invalid notification windows")
    decoded = tuple(
        Window(
            string(row["data_type"]),
            parse_time(string(row["start"])),
            parse_time(string(row["end"])),
            time_basis=cast(TimeBasis, string(row.get("time_basis", "utc")))
            if version == 2
            else "utc",
        )
        for row in (object_dict(value) for value in windows)
    )
    if decoded[0].end - decoded[0].start > timedelta(days=1):
        raise ValueError("notification exceeds one day")
    if mode == "bounded_steps":
        # Messages published before steps were minute-aligned stay queued for up
        # to the retention period; align them so their retries can complete.
        decoded = tuple(
            Window(window.data_type, *minute_envelope(window.start, window.end))
            if window.time_basis == "utc"
            else window
            for window in decoded
        )
    return Notification(
        string(data["notification_id"]),
        string(data["subject_key"]),
        decoded,
        parse_time(string(data["received_at"])),
        acquisition_mode=mode,
    )


class PubSubNotifications:
    def __init__(
        self,
        *,
        topic: str = "",
        endpoint: str = ENDPOINT,
        publisher: Publisher | None = None,
    ) -> None:
        if endpoint != ENDPOINT:
            raise ValueError("Fitbit Pub/Sub endpoint must be the us-west1 regional endpoint")
        self.topic, self.endpoint = topic, endpoint
        self._publisher = publisher

    @classmethod
    def from_env(cls) -> PubSubNotifications:
        return cls(
            topic=os.environ.get("PDP_FITBIT_PUBSUB_TOPIC", ""),
            endpoint=os.environ.get("PDP_FITBIT_PUBSUB_ENDPOINT", ENDPOINT),
        )

    def _publishing_client(self) -> Publisher:
        if not self.topic.startswith("projects/") or "/topics/" not in self.topic:
            raise ValueError("PDP_FITBIT_PUBSUB_TOPIC must be a full resource name")
        if self._publisher is None:
            self._publisher = cast(
                Publisher, pubsub_v1.PublisherClient(client_options={"api_endpoint": self.endpoint})
            )
        return self._publisher

    def publish(self, notification: Notification) -> str:
        fields = asdict(notification)
        version = 2 if notification.acquisition_mode == "bounded_steps" else 1
        if version == 1:
            for window in fields["windows"]:
                del window["time_basis"]
        if notification.acquisition_mode == "legacy":
            del fields["acquisition_mode"]
        data = json.dumps(
            {"schema_version": version, **fields},
            default=lambda value: value.isoformat(),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
        if len(data) > 1024 * 1024:
            raise ValueError("notification exceeds size limit")
        return self._publishing_client().publish(self.topic, data).result(timeout=30)
