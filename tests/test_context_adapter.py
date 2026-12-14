"""Pinned public find contract and hostile provider responses."""

from dataclasses import asdict
import pytest

from kaima.openviking_adapter import ProviderError
from test_openviking_adapter import adapter


TARGET = "viking://resources/kaima/alpha/g1"


def test_find_public_signature_and_no_provider_body(adapter):
    adapter.client.find.return_value = {"resources": [
        {"uri": TARGET + "/artifact/content.txt", "level": 2, "score": .8,
         "abstract": "FAKE", "overview": "FAKE", "content": "FAKE"},
        {"uri": TARGET + "/another", "level": 2},
    ]}
    result = adapter.find_scoped(query="current rule", target_uri=TARGET)
    adapter.client.find.assert_called_once_with(
        query="current rule", target_uri=TARGET, limit=10,
        options={"context_type": "resource", "level": "2"},
    )
    assert [c.rank for c in result] == [1, 2]
    assert result[0].score == .8 and result[1].score is None
    assert set(asdict(result[0])) == {"uri", "rank", "score", "level"}
    assert "FAKE" not in repr(result)


@pytest.mark.parametrize("value", [None, [], {}, {"resources": {}}, {"resources": None}])
def test_invalid_resources_shape_fails(adapter, value):
    adapter.client.find.return_value = value
    with pytest.raises(ProviderError):
        adapter.find_scoped(query="q", target_uri=TARGET)


@pytest.mark.parametrize("update", [
    {"uri": None}, {"uri": 3}, {"uri": ""}, {"level": None}, {"level": "2"},
    {"level": 1}, {"level": True}, {"score": "0.8"}, {"score": True},
    {"score": float("nan")}, {"score": float("inf")}, {"score": float("-inf")},
    {"score": 10**400},
])
def test_invalid_hit_shape_fails(adapter, update):
    adapter.client.find.return_value = {"resources": [{"uri": TARGET + "/id", "level": 2, "score": .8} | update]}
    with pytest.raises(ProviderError):
        adapter.find_scoped(query="q", target_uri=TARGET)


def test_empty_find_is_valid(adapter):
    adapter.client.find.return_value = {"resources": []}
    assert adapter.find_scoped(query="q", target_uri=TARGET) == ()
