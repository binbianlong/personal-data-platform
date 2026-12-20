"""One device's pending state is never delivered as the other source."""

import pytest

from personal_data_platform.biome.collector_state import CollectorState
from personal_data_platform.biome.runtime import load_pending
from personal_data_platform.sources.iphone_screen_time.adapter import IPhoneScreenTimeSource
from personal_data_platform.sources.mac_screen_time.adapter import MacScreenTimeSource
from tests.screen_time_helpers import NOW


@pytest.mark.parametrize(
    ("owner", "other"),
    [
        (IPhoneScreenTimeSource, MacScreenTimeSource),
        (MacScreenTimeSource, IPhoneScreenTimeSource),
    ],
)
def test_pending_state_rejects_the_other_source(tmp_path, owner, other):
    state = CollectorState(tmp_path / "state.db", source_id=owner.source_id)
    pending = state.prepare(
        device_key="b" * 64,
        stream=owner.stream,
        segment_key="c" * 64,
        raw_bytes=b"snapshot",
        observed_at=NOW,
    )
    assert pending.identity.object_key.startswith(f"raw/{owner.source_id}/")
    with pytest.raises(ValueError, match="different source"):
        load_pending(state, object(), source=other())
    assert [value.identity for value in state.pending()] == [pending.identity]
