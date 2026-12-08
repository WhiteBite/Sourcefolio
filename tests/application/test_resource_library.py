from __future__ import annotations

from sourcefolio.application.resource_enrichment import ResourceEnrichmentIndexEntry
from sourcefolio.application.resource_library import (
    ResourceReader,
    derived_repo_url,
    resource_record_view,
)
from sourcefolio.domain.common import content_id
from sourcefolio.domain.registry import Candidate, CandidateKind, FitLevel

PROJECT = "sourcefolio"


def make_candidate(
    key: str,
    kind: CandidateKind,
    *,
    mention_count: int = 1,
    project_id: str = PROJECT,
    stale: bool = False,
) -> Candidate:
    mention_ids = tuple(sorted(f"men_{index:064x}" for index in range(mention_count)))
    return Candidate(
        candidate_id=content_id("cand", {"project_id": project_id, "key": key}),
        project_id=project_id,
        key=key,
        kind=kind,
        title=f"Title {key}",
        fit=FitLevel.HIGH,
        mention_ids=mention_ids,
        source_ids=tuple(sorted(f"src_{index:064x}" for index in range(mention_count))),
        mention_count=mention_count,
        stale=stale,
    )


def make_entry(
    key: str,
    *,
    url: str | None = None,
    name: str = "",
    one_liner: str = "",
    confidence: str = "high",
) -> ResourceEnrichmentIndexEntry:
    return ResourceEnrichmentIndexEntry(
        key=key,
        kind="tool",
        project_id=PROJECT,
        name=name,
        url=url,
        one_liner=one_liner,
        confidence=confidence,
        updated_at="2026-11-03T12:00:00+00:00",
    )


def test_reader_merges_enrichment_with_candidates() -> None:
    candidates = [make_candidate("alpha-tool", CandidateKind.TOOL, mention_count=3)]
    entries = {
        "alpha-tool": make_entry(
            "alpha-tool",
            url="https://alpha.example.com",
            name="Alpha",
            one_liner="инструмент альфа",
        )
    }

    reader = ResourceReader(entries, candidates)
    records = reader.all_resources()

    assert len(records) == 1
    record = records[0]
    assert record.name == "Alpha"
    assert record.url == "https://alpha.example.com"
    assert record.url_source == "llm"
    assert record.one_liner == "инструмент альфа"
    assert record.mention_count == 3
    assert record.confidence == "high"
    assert reader.has_enrichment is True


def test_reader_derives_url_from_repo_key_without_enrichment() -> None:
    candidates = [make_candidate("repo:github.com/org/alpha", CandidateKind.REPOSITORY)]

    reader = ResourceReader({}, candidates)
    record = reader.all_resources()[0]

    assert record.url == "https://github.com/org/alpha"
    assert record.url_source == "key"
    assert record.one_liner == ""
    assert record.confidence is None
    assert reader.has_enrichment is False


def test_reader_prefers_llm_url_over_key_derived() -> None:
    candidates = [make_candidate("repo:github.com/org/alpha", CandidateKind.REPOSITORY)]
    entries = {
        "repo:github.com/org/alpha": make_entry(
            "repo:github.com/org/alpha",
            url="https://alpha.dev",
        )
    }

    record = ResourceReader(entries, candidates).all_resources()[0]

    assert record.url == "https://alpha.dev"
    assert record.url_source == "llm"


def test_derived_repo_url_requires_owner_and_name() -> None:
    assert derived_repo_url("repo:github.com/org") is None
    assert derived_repo_url("github-com-org-alpha") is None
    assert derived_repo_url("repo:github.com/org/repo/extra") == "https://github.com/org/repo"


def test_reader_sorts_by_mention_count_descending() -> None:
    candidates = [
        make_candidate("low-mentions", CandidateKind.TOOL, mention_count=1),
        make_candidate("many-mentions", CandidateKind.TOOL, mention_count=5),
        make_candidate("mid-mentions", CandidateKind.SERVICE, mention_count=3),
    ]

    keys = [record.key for record in ResourceReader({}, candidates).all_resources()]

    assert keys == ["many-mentions", "mid-mentions", "low-mentions"]


def test_reader_excludes_non_resource_kinds_and_stale() -> None:
    candidates = [
        make_candidate("technique-one", CandidateKind.TECHNIQUE),
        make_candidate("topic-one", CandidateKind.TOPIC),
        make_candidate("stale-tool", CandidateKind.TOOL, stale=True),
        make_candidate("live-tool", CandidateKind.TOOL),
    ]

    keys = [record.key for record in ResourceReader({}, candidates).all_resources()]

    assert keys == ["live-tool"]


def test_reader_for_kind_and_search_filter() -> None:
    candidates = [
        make_candidate("alpha-tool", CandidateKind.TOOL),
        make_candidate("beta-service", CandidateKind.SERVICE),
    ]
    entries = {"alpha-tool": make_entry("alpha-tool", name="Alpha", one_liner="альфа тул")}
    reader = ResourceReader(entries, candidates)

    assert [record.key for record in reader.for_kind("service")] == ["beta-service"]
    assert [record.key for record in reader.search_filter("альфа")] == ["alpha-tool"]
    assert len(reader.search_filter("")) == 2
    assert len(reader.search_filter("beta")) == 1


def test_resource_record_view_is_json_ready() -> None:
    candidate = make_candidate("alpha-tool", CandidateKind.TOOL, mention_count=2)
    record = ResourceReader({}, [candidate]).all_resources()[0]

    view = resource_record_view(record)

    assert view["key"] == "alpha-tool"
    assert view["mention_count"] == 2
    assert view["source_ids"] == list(record.source_ids)
    assert view["url"] is None
    assert view["project_id"] == PROJECT
