from __future__ import annotations

import pytest

from sourcefolio.application.classification import ClassificationReader
from sourcefolio.application.project_fit import (
    Project,
    ProjectFitIndexEntry,
    ProjectFitMatch,
)

PROJECTS = (
    Project(id="midas", name="MidasAI", description="trading bot", collections=("Нейронки",)),
    Project(id="mafiin", name="Mafiin", description="party game", collections=("Идеи",)),
)


def llm_entry(
    source_id: str,
    matches: tuple[ProjectFitMatch, ...],
) -> ProjectFitIndexEntry:
    return ProjectFitIndexEntry(
        source_id=source_id,
        capture_id="cap",
        url="https://example.com",
        title="title",
        relevant=True,
        summary="summary",
        matches=matches,
        projects_key="key",
        updated_at="2026-11-03T12:00:00+00:00",
    )


def match(project_id: str, fit: str, feature: str = "feat", why: str = "why") -> ProjectFitMatch:
    return ProjectFitMatch(project_id=project_id, fit=fit, feature=feature, why=why)


def reader(
    entries: dict[str, ProjectFitIndexEntry] | None = None,
    source_collections: dict[str, tuple[str, ...]] | None = None,
    projects: tuple[Project, ...] = PROJECTS,
) -> ClassificationReader:
    return ClassificationReader(entries or {}, projects, source_collections=source_collections)


def test_llm_only_match_uses_llm_signal() -> None:
    entries = {"src_a": llm_entry("src_a", (match("midas", "high"),))}
    classification = reader(entries).for_source("src_a")

    assert len(classification.matches) == 1
    item = classification.matches[0]
    assert item.project_id == "midas"
    assert item.fit == "high"
    assert item.feature == "feat"
    assert item.why == "why"
    assert item.signal == "llm"


def test_collection_only_match_is_medium_deterministic() -> None:
    classification = reader(
        source_collections={"src_b": ("нейронки",)},
    ).for_source("src_b")

    assert len(classification.matches) == 1
    item = classification.matches[0]
    assert item.project_id == "midas"
    assert item.fit == "medium"
    assert item.feature == ""
    assert item.signal == "collection"


def test_collection_normalization_is_case_and_space_insensitive() -> None:
    classification = reader(
        source_collections={"src_b": ("  НЕЙРОНКИ  ",)},
    ).for_source("src_b")

    assert [item.project_id for item in classification.matches] == ["midas"]


def test_merged_signals_take_max_fit_and_keep_llm_details() -> None:
    entries = {"src_a": llm_entry("src_a", (match("midas", "low"),))}
    classification = reader(entries, {"src_a": ("Нейронки",)}).for_source("src_a")

    assert len(classification.matches) == 1
    item = classification.matches[0]
    assert item.signal == "llm+collection"
    assert item.fit == "medium"
    assert item.feature == "feat"
    assert item.why == "why"


def test_merged_signals_keep_higher_llm_fit() -> None:
    entries = {"src_a": llm_entry("src_a", (match("midas", "high"),))}
    classification = reader(entries, {"src_a": ("Нейронки",)}).for_source("src_a")

    item = classification.matches[0]
    assert item.signal == "llm+collection"
    assert item.fit == "high"


def test_matches_sorted_by_fit_rank_then_project_id() -> None:
    entries = {
        "src_a": llm_entry(
            "src_a",
            (match("mafiin", "high"), match("midas", "low")),
        )
    }
    classification = reader(entries).for_source("src_a")

    assert [(item.project_id, item.fit) for item in classification.matches] == [
        ("mafiin", "high"),
        ("midas", "low"),
    ]


def test_unclassified_source_returns_empty_matches() -> None:
    classification = reader().for_source("src_unknown")

    assert classification.source_id == "src_unknown"
    assert classification.matches == ()


def test_llm_matches_for_unknown_projects_are_dropped() -> None:
    entries = {"src_a": llm_entry("src_a", (match("ghost", "high"),))}

    assert reader(entries).for_source("src_a").matches == ()


def test_source_ids_for_project_and_min_fit() -> None:
    entries = {
        "src_high": llm_entry("src_high", (match("midas", "high"),)),
        "src_low": llm_entry("src_low", (match("midas", "low"),)),
    }
    instance = reader(entries, {"src_coll": ("Нейронки",)})

    assert instance.source_ids_for_project("midas") == frozenset(
        {"src_high", "src_low", "src_coll"}
    )
    assert instance.source_ids_for_project("midas", min_fit="medium") == frozenset(
        {"src_high", "src_coll"}
    )
    assert instance.source_ids_for_project("midas", min_fit="high") == frozenset({"src_high"})
    assert instance.source_ids_for_project("unknown-project") == frozenset()
    with pytest.raises(ValueError):
        instance.source_ids_for_project("midas", min_fit="bogus")


def test_coverage_counts() -> None:
    entries = {
        "src_high": llm_entry("src_high", (match("midas", "high"), match("mafiin", "low"))),
        "src_low": llm_entry("src_low", (match("midas", "low"),)),
    }
    instance = reader(entries, {"src_coll": ("Идеи",)})

    coverage = instance.coverage(["src_high", "src_low", "src_coll", "src_none"])

    assert coverage.total_sources == 4
    assert coverage.classified_sources == 3
    assert coverage.unclassified_sources == 1
    by_id = {item.project_id: item for item in coverage.per_project}
    assert (by_id["midas"].high, by_id["midas"].medium, by_id["midas"].low) == (1, 0, 1)
    assert (by_id["mafiin"].high, by_id["mafiin"].medium, by_id["mafiin"].low) == (0, 1, 1)
    assert [item.project_id for item in coverage.per_project] == ["mafiin", "midas"]


def test_coverage_empty_input() -> None:
    coverage = reader().coverage([])

    assert coverage.total_sources == 0
    assert coverage.classified_sources == 0
    assert coverage.unclassified_sources == 0
    assert len(coverage.per_project) == 2
