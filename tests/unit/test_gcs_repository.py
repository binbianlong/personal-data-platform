from __future__ import annotations

import base64
import gzip
import hashlib
from datetime import UTC, datetime
from typing import Any

import google_crc32c
import pytest
from google.api_core.exceptions import Forbidden, NotFound, PreconditionFailed

from personal_data_platform.sources.owntracks.adapter import OwnTracksSource
from personal_data_platform.storage.gcs import GCSRawRepository

OBSERVED_AT = datetime(2026, 8, 27, tzinfo=UTC)


class _ListedBlob:
    def __init__(
        self,
        name: str,
        time_created: datetime | None,
        generation: int | None = 1,
    ) -> None:
        self.name = name
        self.time_created = time_created
        self.generation = generation


class _Iterator:
    def __init__(self, pages: list[list[_ListedBlob]]) -> None:
        self.pages = pages


class _Blob:
    def __init__(self, bucket: _Bucket, name: str, generation: int | None = None) -> None:
        self._bucket = bucket
        self.name = name
        self.generation = generation
        self.content_encoding: str | None = None
        self.time_created = None
        self.custom_time = None

    def upload_from_string(self, data: bytes, **kwargs: Any) -> None:
        self._bucket.upload_calls.append(
            {
                "name": self.name,
                "data": data,
                "content_encoding": self.content_encoding,
                **kwargs,
            }
        )
        if self._bucket.upload_error is not None:
            raise self._bucket.upload_error
        self.generation = self._bucket.next_generation
        self.time_created = datetime(2026, 10, 5, tzinfo=UTC)
        self._bucket.next_generation += 1
        self._bucket.objects[self.name] = data

    def reload(self):
        raise AssertionError("new upload must return metadata without a HEAD")

    def download_as_bytes(self, **kwargs: Any) -> bytes:
        self._bucket.download_calls.append(
            {"name": self.name, "generation": self.generation, **kwargs}
        )
        if self.name not in self._bucket.objects:
            raise NotFound("missing")
        return self._bucket.objects[self.name]


class _Bucket:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.upload_calls: list[dict[str, Any]] = []
        self.download_calls: list[dict[str, Any]] = []
        self.blob_calls: list[tuple[str, int | None]] = []
        self.next_generation = 1
        self.upload_error: Exception | None = None

    def blob(self, name: str, generation: int | None = None) -> _Blob:
        self.blob_calls.append((name, generation))
        return _Blob(self, name, generation)


class FakeGCSClient:
    def __init__(self) -> None:
        self.bucket_ref = _Bucket()
        self.list_pages: list[list[_ListedBlob]] = []
        self.list_calls: list[dict[str, Any]] = []

    def bucket(self, name: str) -> _Bucket:
        assert name == "synthetic-bucket"
        return self.bucket_ref

    def list_blobs(self, bucket: _Bucket, **kwargs: Any) -> _Iterator:
        assert bucket is self.bucket_ref
        self.list_calls.append(kwargs)
        return _Iterator(
            [
                [blob for blob in page if blob.name.startswith(kwargs["prefix"])]
                for page in self.list_pages
            ]
        )


def _key(observed_at: datetime = OBSERVED_AT, sha256: str = "a" * 64) -> str:
    return (
        f"raw/owntracks/v1/{'1' * 64}/location/{observed_at:%Y/%m/%d}/"
        f"{observed_at:%Y%m%dT%H%M%SZ}_{sha256}.json.gz"
    )


def test_put_compressed_raw_is_create_only_and_marks_precompressed_gzip() -> None:
    client = FakeGCSClient()
    repository = GCSRawRepository(
        client=client, bucket="synthetic-bucket", source=OwnTracksSource()
    )
    raw_bytes = b"synthetic-location"
    key = _key(sha256=hashlib.sha256(raw_bytes).hexdigest())

    repository.put_compressed_raw(key, gzip.compress(raw_bytes, mtime=0))
    assert len(client.bucket_ref.upload_calls) == 1
    assert client.bucket_ref.upload_calls[0]["name"] == key
    call = client.bucket_ref.upload_calls[0]
    assert gzip.decompress(call["data"]) == raw_bytes
    assert call["content_encoding"] == "gzip"
    assert call["content_type"] == "application/octet-stream"
    assert call["if_generation_match"] == 0
    assert call["checksum"] == "crc32c"
    assert call["crc32c_checksum_value"] == base64.b64encode(
        google_crc32c.Checksum(call["data"]).digest()
    ).decode("ascii")
    assert call["retry"] is not None
    assert client.list_calls == []


def test_put_raw_object_uses_upload_generation_without_get_or_list():
    client = FakeGCSClient()
    repository = GCSRawRepository(
        client=client, bucket="synthetic-bucket", source=OwnTracksSource()
    )
    raw = b"synthetic-location"
    key = _key(sha256=hashlib.sha256(raw).hexdigest())
    stored = repository.put_raw_object(key, gzip.compress(raw, mtime=0))
    assert stored.storage_generation == 1
    assert stored.storage_created_at == datetime(2026, 10, 5, tzinfo=UTC)
    assert client.bucket_ref.download_calls == []
    assert client.list_calls == []


def test_create_precondition_failure_is_the_only_idempotent_existing_result() -> None:
    client = FakeGCSClient()
    repository = GCSRawRepository(
        client=client, bucket="synthetic-bucket", source=OwnTracksSource()
    )
    key = _key()
    client.bucket_ref.upload_error = PreconditionFailed("already exists")

    repository.put_compressed_raw(key, b"gzip")

    client.bucket_ref.upload_error = Forbidden("denied")
    with pytest.raises(Forbidden, match="denied"):
        repository.put_compressed_raw(key, b"gzip")


def test_get_raw_disables_gcs_content_transcoding() -> None:
    client = FakeGCSClient()
    compressed = gzip.compress(b"synthetic-location", mtime=0)
    key = _key()
    client.bucket_ref.objects[key] = compressed
    repository = GCSRawRepository(
        client=client, bucket="synthetic-bucket", source=OwnTracksSource()
    )

    downloaded = repository.get_raw(key, generation=7)

    assert downloaded == compressed
    assert client.bucket_ref.download_calls == [
        {
            "name": key,
            "generation": 7,
            "raw_download": True,
            "if_generation_match": 7,
        }
    ]


def test_list_raw_follows_pages_ignores_other_objects_and_sorts_replay_order() -> None:
    client = FakeGCSClient()
    earlier = _key(datetime(2026, 8, 27, 1, tzinfo=UTC), "a" * 64)
    later = _key(datetime(2026, 8, 27, 2, tzinfo=UTC), "b" * 64)
    earlier_created = datetime(2026, 8, 28, tzinfo=UTC)
    later_created = datetime(2026, 8, 29, tzinfo=UTC)
    client.list_pages = [
        [
            _ListedBlob(later, later_created),
            _ListedBlob("diagnostics/not-raw", OBSERVED_AT),
        ],
        [_ListedBlob(earlier, earlier_created)],
    ]
    repository = GCSRawRepository(
        client=client, bucket="synthetic-bucket", source=OwnTracksSource()
    )

    observations = repository.list_raw()

    assert [item.key for item in observations] == [earlier, later]
    assert [item.storage_created_at for item in observations] == [earlier_created, later_created]
    assert [item.storage_generation for item in observations] == [1, 1]
    assert client.list_calls == [
        {"prefix": "raw/owntracks/v1/"},
    ]


def test_list_raw_rejects_missing_gcs_creation_time() -> None:
    client = FakeGCSClient()
    client.list_pages = [[_ListedBlob(_key(), None)]]
    repository = GCSRawRepository(
        client=client, bucket="synthetic-bucket", source=OwnTracksSource()
    )

    with pytest.raises(RuntimeError, match="time_created"):
        repository.list_raw()


@pytest.mark.parametrize(
    "key",
    [
        "raw/owntracks/v1/unpseudonymized.json.gz",
        _key().replace("/location/", "/unregistered/"),
    ],
    ids=["missing-device-key", "unknown-stream"],
)
def test_list_raw_rejects_noncanonical_objects(key) -> None:
    client = FakeGCSClient()
    client.list_pages = [[_ListedBlob(key, OBSERVED_AT)]]
    repository = GCSRawRepository(
        client=client, bucket="synthetic-bucket", source=OwnTracksSource()
    )

    with pytest.raises(RuntimeError, match="noncanonical"):
        repository.list_raw()


def test_list_raw_rejects_missing_gcs_generation() -> None:
    client = FakeGCSClient()
    client.list_pages = [[_ListedBlob(_key(), OBSERVED_AT, None)]]
    repository = GCSRawRepository(
        client=client, bucket="synthetic-bucket", source=OwnTracksSource()
    )

    with pytest.raises(RuntimeError, match="generation"):
        repository.list_raw()


def test_gcs_lists_only_the_selected_source_prefix() -> None:
    client = FakeGCSClient()
    client.list_pages = [[_ListedBlob(_key().replace("owntracks", "other"), OBSERVED_AT)]]
    repository = GCSRawRepository(
        client=client, bucket="synthetic-bucket", source=OwnTracksSource()
    )
    assert repository.list_raw() == []


def test_raw_codec_rejects_unknown_schema() -> None:
    with pytest.raises(ValueError, match="invalid OwnTracks"):
        OwnTracksSource().validate_raw_key(_key().replace("/v1/", "/v2/"))


def test_gcs_rejects_foreign_listing_prefix_before_cloud_access() -> None:
    client = FakeGCSClient()
    repository = GCSRawRepository(
        client=client, bucket="synthetic-bucket", source=OwnTracksSource()
    )
    with pytest.raises(ValueError, match="selected source namespace"):
        repository.list_raw("raw/another_source/v1/")
    assert client.list_calls == []
