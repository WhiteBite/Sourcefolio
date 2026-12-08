from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sourcefolio.adapters.filesystem import (
    FileSystemRegistryRouteStore,
    FileSystemRegistrySnapshotStore,
    FileSystemResourceEnrichmentIndex,
)
from sourcefolio.adapters.filesystem.llm_cache import FileSystemLlmCache
from sourcefolio.application.registry_build import RegistryBuilder, RegistryBuildQuery
from sourcefolio.application.resource_enrichment import (
    ResourceEnrichment,
    ResourceEnrichmentQuery,
    ResourceEnrichmentRunner,
    _build_user_prompt,
    _cache_key,
    parse_index,
)
from sourcefolio.domain.common import ActorKind, Provenance, content_id
from sourcefolio.domain.registry import (
    AnchorField,
    CandidateKind,
    CandidateMention,
    FitLevel,
    MentionAnchor,
    RegistryRoute,
    RouteVerdict,
)

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
PROJECT = "sourcefolio"

MentionSpec = tuple[str, CandidateKind, str]


def _mention(key: str, kind: CandidateKind, title: str, quote: str) -> CandidateMention:
    anchor = MentionAnchor(
        field=AnchorField.DESCRIPTION,
        quote=quote,
        start_char=0,
        end_char=len(quote),
    )
    return CandidateMention(
        mention_id=content_id(
            "men",
            {
                "candidate_key": key,
                "kind": kind,
                "title": title,
                "fit": FitLevel.HIGH,
                "anchor": anchor.model_dump(mode="json"),
            },
        ),
        candidate_key=key,
        kind=kind,
        title=title,
        fit=FitLevel.HIGH,
        anchor=anchor,
    )


def write_registry(derived: Path, specs: list[tuple[MentionSpec, str]]) -> None:
    routes = FileSystemRegistryRouteStore(derived)
    for position, ((key, kind, title), quote) in enumerate(specs):
        suffix = f"{position:064x}"
        identity = {
            "source_id": "src_" + suffix,
            "capture_id": "cap_" + suffix,
            "project_id": PROJECT,
            "model": "test-model",
            "prompt_fingerprint": "0123456789abcdef",
        }
        routes.save(
            RegistryRoute(
                route_id=content_id("rt", identity),
                source_id="src_" + suffix,
                capture_id="cap_" + suffix,
                source_url="https://example.com/source",
                source_title="Source",
                project_id=PROJECT,
                model="test-model",
                prompt_fingerprint="0123456789abcdef",
                verdict=RouteVerdict.CANDIDATE,
                mentions=(_mention(key, kind, title, quote),),
                fit=FitLevel.HIGH,
                pre_rank=1,
                captured_at=NOW,
                provenance=Provenance(
                    actor_kind=ActorKind.TOOL,
                    actor_id="agent",
                    method="registry-test",
                ),
                created_at=NOW,
            )
        )
    RegistryBuilder(
        routes=routes,
        snapshots=FileSystemRegistrySnapshotStore(derived),
        projects={PROJECT: "Sourcefolio"},
        clock=lambda: NOW,
    ).run(RegistryBuildQuery())


def spec(key: str, kind: CandidateKind, title: str) -> tuple[MentionSpec, str]:
    return (key, kind, title), f"evidence quote for {key}"


class FakeChatClient:
    def __init__(self, responses: dict[str, object] | None = None) -> None:
        self.calls = 0
        self.prompts: list[str] = []
        self._responses = responses or {}

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        self.prompts.append(user_prompt)
        for marker, payload in self._responses.items():
            if marker in user_prompt:
                if isinstance(payload, str):
                    return payload
                return "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
        return json.dumps(
            {"name": "X", "url": None, "one_liner": "строка", "confidence": "unknown"}
        )


def runner(derived: Path, client: FakeChatClient) -> ResourceEnrichmentRunner:
    return ResourceEnrichmentRunner(
        snapshots=FileSystemRegistrySnapshotStore(derived),
        routes=FileSystemRegistryRouteStore(derived),
        client=client,
        cache=FileSystemLlmCache(derived, namespace=ResourceEnrichmentRunner.CACHE_NAMESPACE),
        index=FileSystemResourceEnrichmentIndex(derived),
        model="test-model",
        clock=lambda: NOW,
        sleep=lambda _: None,
    )


def test_enrichment_processes_only_resource_kinds(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    write_registry(
        derived,
        [
            spec("repo:github.com/org/alpha", CandidateKind.REPOSITORY, "Alpha"),
            spec("beta-tool", CandidateKind.TOOL, "Beta"),
            spec("gamma-technique", CandidateKind.TECHNIQUE, "Gamma"),
        ],
    )
    client = FakeChatClient()

    report = runner(derived, client).run(ResourceEnrichmentQuery(batch_size=1))

    assert report.items_scanned == 2
    assert report.failed == 0
    assert {item.key for item in report.results} == {"repo:github.com/org/alpha", "beta-tool"}
    index = json.loads((derived / "resource-enrichment" / "index.json").read_text("utf-8"))
    assert set(index["items"]) == {"repo:github.com/org/alpha", "beta-tool"}
    assert report.per_kind["repository"] == 1
    assert report.per_kind["tool"] == 1


def test_enrichment_prompt_includes_evidence_quotes(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    write_registry(derived, [spec("beta-tool", CandidateKind.TOOL, "Beta")])
    client = FakeChatClient()

    runner(derived, client).run(ResourceEnrichmentQuery(batch_size=1))

    assert client.calls == 1
    assert "evidence quote for beta-tool" in client.prompts[0]
    assert "Kind: tool" in client.prompts[0]


def test_enrichment_batches_candidates_in_one_call(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    write_registry(
        derived,
        [
            spec("alpha-tool", CandidateKind.TOOL, "Alpha"),
            spec("beta-tool", CandidateKind.TOOL, "Beta"),
        ],
    )
    snapshot = FileSystemRegistrySnapshotStore(derived).load_latest()
    assert snapshot is not None
    ids = {candidate.key: candidate.candidate_id for candidate in snapshot.candidates}

    class BatchClient(FakeChatClient):
        def complete(self, system_prompt: str, user_prompt: str) -> str:
            self.calls += 1
            return json.dumps(
                [
                    {
                        "id": ids["alpha-tool"],
                        "name": "Alpha",
                        "url": "https://alpha.example.com",
                        "one_liner": "альфа",
                        "confidence": "high",
                    },
                    {
                        "id": ids["beta-tool"],
                        "name": "Beta",
                        "url": None,
                        "one_liner": "бета",
                        "confidence": "medium",
                    },
                ]
            )

    client = BatchClient()
    report = runner(derived, client).run(ResourceEnrichmentQuery(batch_size=8))

    assert client.calls == 1
    assert report.processed == 2
    entries = parse_index(FileSystemResourceEnrichmentIndex(derived).load())
    assert entries["alpha-tool"].url == "https://alpha.example.com"
    assert entries["beta-tool"].url is None


def test_enrichment_skips_cached_on_rerun(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    write_registry(derived, [spec("alpha-tool", CandidateKind.TOOL, "Alpha")])
    runner(derived, FakeChatClient()).run(ResourceEnrichmentQuery(batch_size=1))

    client = FakeChatClient()
    report = runner(derived, client).run(ResourceEnrichmentQuery(batch_size=1))

    assert (report.processed, report.skipped_cached, report.failed) == (0, 1, 0)
    assert client.calls == 0


def test_enrichment_malformed_json_fails_with_retries(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    write_registry(derived, [spec("alpha-tool", CandidateKind.TOOL, "Alpha")])
    client = FakeChatClient({"alpha-tool": "not json at all"})

    report = runner(derived, client).run(ResourceEnrichmentQuery(batch_size=1))

    assert report.failed == 1
    assert client.calls == 5
    assert report.results[0].error is not None
    assert not (derived / "resource-enrichment" / "index.json").exists() or not parse_index(
        FileSystemResourceEnrichmentIndex(derived).load()
    )


def test_enrichment_drops_url_when_confidence_is_low_or_unknown() -> None:
    low = ResourceEnrichment.from_payload(
        {
            "name": "Alpha",
            "url": "https://alpha.example.com",
            "one_liner": "альфа",
            "confidence": "low",
        }
    )
    assert low.url is None
    unknown = ResourceEnrichment.from_payload(
        {
            "name": "Alpha",
            "url": "https://alpha.example.com",
            "one_liner": "альфа",
            "confidence": "unknown",
        }
    )
    assert unknown.url is None
    high = ResourceEnrichment.from_payload(
        {
            "name": "Alpha",
            "url": "https://alpha.example.com",
            "one_liner": "альфа",
            "confidence": "high",
        }
    )
    assert high.url == "https://alpha.example.com"


def test_enrichment_unknown_confidence_value_becomes_unknown() -> None:
    result = ResourceEnrichment.from_payload(
        {"name": "Alpha", "url": None, "one_liner": "альфа", "confidence": "absolutely"}
    )
    assert result.confidence == "unknown"


def test_enrichment_rejects_non_http_urls() -> None:
    result = ResourceEnrichment.from_payload(
        {"name": "A", "url": "javascript:alert(1)", "one_liner": "x", "confidence": "high"}
    )
    assert result.url is None
    spaced = ResourceEnrichment.from_payload(
        {"name": "A", "url": "https://exa mple.com", "one_liner": "x", "confidence": "high"}
    )
    assert spaced.url is None


def test_enrichment_dry_run_writes_nothing(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    write_registry(derived, [spec("alpha-tool", CandidateKind.TOOL, "Alpha")])
    client = FakeChatClient()

    report = runner(derived, client).run(ResourceEnrichmentQuery(dry_run=True))

    assert report.dry_run is True
    assert client.calls == 0
    assert len(report.previews) == 1
    assert not (derived / "resource-enrichment").exists()


def test_enrichment_without_snapshot_scans_nothing(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    report = runner(derived, FakeChatClient()).run(ResourceEnrichmentQuery())

    assert report.items_scanned == 0
    assert report.snapshot_id is None


def test_cache_key_is_stable_and_model_aware(tmp_path: Path) -> None:
    derived = tmp_path / "derived"
    write_registry(derived, [spec("alpha-tool", CandidateKind.TOOL, "Alpha")])
    snapshot = FileSystemRegistrySnapshotStore(derived).load_latest()
    assert snapshot is not None
    candidate = snapshot.candidates[0]
    prompt = _build_user_prompt(candidate, ("quote one",))

    first = _cache_key(candidate.key, prompt, model="m")
    assert first == _cache_key(candidate.key, prompt, model="m")
    assert first != _cache_key(candidate.key, prompt, model="n")
    assert "/" not in first
    assert ":" not in first


def test_repo_key_cache_filename_is_windows_safe(tmp_path: Path) -> None:
    key = _cache_key("repo:github.com/org/alpha", "prompt", model="m")
    assert ":" not in key
    assert "/" not in key
