from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sourcefolio import cli
from sourcefolio.adapters.filesystem import (
    FileSystemRegistryRouteStore,
    FileSystemRegistrySnapshotStore,
)
from sourcefolio.application.registry_build import RegistryBuilder, RegistryBuildQuery
from sourcefolio.cli import main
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


class FakeChatClient:
    instances: list[FakeChatClient] = []

    def __init__(self, config: object = None) -> None:
        self.calls = 0
        FakeChatClient.instances.append(self)

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        return json.dumps(
            {
                "name": "Alpha",
                "url": "https://alpha.example.com",
                "one_liner": "альфа инструмент",
                "confidence": "high",
            }
        )


def write_registry(derived: Path, key: str, kind: CandidateKind, quote: str) -> None:
    anchor = MentionAnchor(
        field=AnchorField.DESCRIPTION,
        quote=quote,
        start_char=0,
        end_char=len(quote),
    )
    mention = CandidateMention(
        mention_id=content_id(
            "men",
            {
                "candidate_key": key,
                "kind": kind,
                "title": "Alpha",
                "fit": FitLevel.HIGH,
                "anchor": anchor.model_dump(mode="json"),
            },
        ),
        candidate_key=key,
        kind=kind,
        title="Alpha",
        fit=FitLevel.HIGH,
        anchor=anchor,
    )
    suffix = "0" * 64
    identity = {
        "source_id": "src_" + suffix,
        "capture_id": "cap_" + suffix,
        "project_id": PROJECT,
        "model": "test-model",
        "prompt_fingerprint": "0123456789abcdef",
    }
    routes = FileSystemRegistryRouteStore(derived)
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
            mentions=(mention,),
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


def enrich_args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "resource-enrich",
        "--derived-dir",
        str(tmp_path / "derived"),
        "--api-key",
        "test-key",
        "--model",
        "test-model",
        *extra,
    ]


def test_resource_enrich_and_library_cli(tmp_path: Path, capsys, monkeypatch) -> None:
    derived = tmp_path / "derived"
    write_registry(derived, "alpha-tool", CandidateKind.TOOL, "alpha evidence quote")
    monkeypatch.setattr(cli, "OpenAIChatClient", FakeChatClient)

    assert main(enrich_args(tmp_path, "--batch-size", "1")) == 0
    report = json.loads(capsys.readouterr().out)

    assert report["processed"] == 1
    assert report["failed"] == 0
    assert report["per_kind"]["tool"] == 1
    assert (derived / "resource-enrichment" / "index.json").is_file()

    assert main(["resource-library", "--derived-dir", str(derived)]) == 0
    library = json.loads(capsys.readouterr().out)

    assert library["enriched"] is True
    assert library["count"] == 1
    resource = library["resources"][0]
    assert resource["key"] == "alpha-tool"
    assert resource["name"] == "Alpha"
    assert resource["url"] == "https://alpha.example.com"
    assert resource["url_source"] == "llm"
    assert resource["one_liner"] == "альфа инструмент"

    assert main(["resource-library", "--derived-dir", str(derived), "--kind", "service"]) == 0
    filtered = json.loads(capsys.readouterr().out)
    assert filtered["count"] == 0


def test_resource_enrich_dry_run_writes_nothing(tmp_path: Path, capsys, monkeypatch) -> None:
    derived = tmp_path / "derived"
    write_registry(derived, "alpha-tool", CandidateKind.TOOL, "alpha evidence quote")
    monkeypatch.setattr(cli, "OpenAIChatClient", FakeChatClient)

    assert main(enrich_args(tmp_path, "--dry-run")) == 0
    output = json.loads(capsys.readouterr().out)

    assert output["dry_run"] is True
    assert output["items_scanned"] == 1
    assert not (derived / "resource-enrichment").exists()


def test_resource_library_derives_repo_url_without_enrichment(tmp_path: Path, capsys) -> None:
    derived = tmp_path / "derived"
    write_registry(
        derived,
        "repo:github.com/org/alpha",
        CandidateKind.REPOSITORY,
        "repo evidence quote",
    )

    assert main(["resource-library", "--derived-dir", str(derived)]) == 0
    library = json.loads(capsys.readouterr().out)

    assert library["enriched"] is False
    resource = library["resources"][0]
    assert resource["url"] == "https://github.com/org/alpha"
    assert resource["url_source"] == "key"
    assert resource["one_liner"] == ""
