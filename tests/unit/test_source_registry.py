import pytest

from personal_data_platform.sources import registry


def test_registry_lists_every_source_in_daily_order() -> None:
    sources = registry.registered_sources()
    assert [(source.source_id, source.stream, source.dbt_selector) for source in sources] == [
        ("fitbit", "health", "tag:fitbit"),
        ("owntracks", "location", "tag:owntracks"),
        ("iphone_screen_time", "app-in-focus", "tag:iphone_screen_time"),
        ("mac_screen_time", "app-usage", "tag:mac_screen_time"),
    ]
    relations = [relation for source in sources for relation in source.required_relations]
    assert len(relations) == len(set(relations))


@pytest.mark.parametrize(
    ("source_id", "stream", "message"),
    [
        ("unregistered", None, "unsupported source"),
        ("screen_time", None, "unsupported source"),
        ("iphone_screen_time", "app-usage", "unsupported stream"),
        ("mac_screen_time", "app-in-focus", "unsupported stream"),
        ("fitbit", "location", "unsupported stream"),
    ],
)
def test_registry_rejects_mixed_or_unknown_scope(source_id, stream, message) -> None:
    with pytest.raises(ValueError, match=message):
        registry.get_source(source_id, stream)
    with pytest.raises(ValueError, match=message):
        registry.get_dbt_selector(source_id, stream)


def test_dbt_stream_requires_its_source() -> None:
    with pytest.raises(ValueError, match="requires --source"):
        registry.get_dbt_selector(None, "app-in-focus")
