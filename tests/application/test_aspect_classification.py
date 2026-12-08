from __future__ import annotations

import pytest

from sourcefolio.application.aspect_classification import AspectReader
from sourcefolio.application.aspect_fit import AspectAssignment, AspectFitIndexEntry


def entry(source_id: str, aspects: tuple[AspectAssignment, ...]) -> AspectFitIndexEntry:
    return AspectFitIndexEntry(
        source_id=source_id,
        capture_id="cap",
        url="https://example.com",
        title="title",
        aspects=aspects,
        summary="summary",
        aspects_key="key",
        updated_at="2026-11-03T12:00:00+00:00",
    )


def aspect(tag: str, confidence: str) -> AspectAssignment:
    return AspectAssignment(tag=tag, confidence=confidence)


def test_for_source_sorts_hits_by_confidence_then_tag() -> None:
    entries = {
        "src": entry(
            "src",
            (
                aspect("meme", "low"),
                aspect("ui-effects", "high"),
                aspect("dev-tool", "high"),
            ),
        )
    }

    hits = AspectReader(entries).for_source("src").hits

    assert [(hit.tag, hit.confidence) for hit in hits] == [
        ("dev-tool", "high"),
        ("ui-effects", "high"),
        ("meme", "low"),
    ]


def test_unknown_source_returns_empty_hits() -> None:
    result = AspectReader({}).for_source("missing")

    assert result.source_id == "missing"
    assert result.hits == ()


def test_source_ids_for_aspect_honors_min_confidence() -> None:
    entries = {
        "high": entry("high", (aspect("ui-effects", "high"),)),
        "medium": entry("medium", (aspect("ui-effects", "medium"),)),
        "low": entry("low", (aspect("ui-effects", "low"),)),
        "other": entry("other", (aspect("meme", "high"),)),
    }
    reader = AspectReader(entries)

    assert reader.source_ids_for_aspect("ui-effects") == frozenset({"high", "medium", "low"})
    assert reader.source_ids_for_aspect("ui-effects", min_confidence="medium") == frozenset(
        {"high", "medium"}
    )
    assert reader.source_ids_for_aspect("ui-effects", min_confidence="high") == frozenset({"high"})


def test_invalid_aspect_or_confidence_raises() -> None:
    reader = AspectReader({})

    with pytest.raises(ValueError, match="unknown aspect"):
        reader.source_ids_for_aspect("bogus")
    with pytest.raises(ValueError, match="min_confidence"):
        reader.source_ids_for_aspect("ui-effects", min_confidence="bogus")


def test_coverage_counts_tagged_untagged_and_confidence() -> None:
    entries = {
        "one": entry(
            "one",
            (aspect("ui-effects", "high"), aspect("llm-feature", "medium")),
        ),
        "two": entry("two", (aspect("ui-effects", "low"),)),
    }
    coverage = AspectReader(entries).coverage(["one", "two", "three"])

    assert coverage.total_sources == 3
    assert coverage.tagged_sources == 2
    assert coverage.untagged_sources == 1
    per_tag = {item.tag: item for item in coverage.per_tag}
    assert per_tag["ui-effects"].total == 2
    assert per_tag["ui-effects"].high == 1
    assert per_tag["ui-effects"].low == 1
    assert per_tag["llm-feature"].medium == 1
    assert len(coverage.per_tag) == 10


def test_coverage_empty_input() -> None:
    coverage = AspectReader({}).coverage([])

    assert coverage.total_sources == 0
    assert coverage.tagged_sources == 0
    assert coverage.untagged_sources == 0
