from __future__ import annotations

import json
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

from sourcefolio import cli
from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemSourcePacketRepository,
)
from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.cli import main
from sourcefolio.domain.common import ActorKind, Provenance
from sourcefolio.domain.source import (
    ArtifactRole,
    CollectionMembership,
    SourceIdentity,
    SourceKind,
)

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


class FakeChatClient:
    instances: list[FakeChatClient] = []

    def __init__(self, config: object = None) -> None:
        self.calls = 0
        FakeChatClient.instances.append(self)

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        if "interface transition" in user_prompt:
            return json.dumps(
                {
                    "aspects": [{"tag": "ui-effects", "confidence": "high"}],
                    "summary": "effects",
                }
            )
        return json.dumps(
            {
                "aspects": [{"tag": "llm-feature", "confidence": "medium"}],
                "summary": "llm",
            }
        )


def add_packet(root: Path, external_id: str, collection: str, desc: str) -> None:
    ArchiveCapture(
        artifacts=FileSystemArtifactStore(root),
        packets=FileSystemSourcePacketRepository(root),
    ).handle(
        ArchiveCaptureCommand(
            source=SourceIdentity(
                platform="tiktok",
                kind=SourceKind.VIDEO,
                external_id=external_id,
                canonical_url=f"https://www.tiktok.com/@x/video/{external_id}",
            ),
            captured_at=NOW,
            collector=Provenance(actor_kind=ActorKind.TOOL, actor_id="test", method="test"),
            collections=(CollectionMembership(name=collection),),
            artifacts=(
                ArtifactPayload(
                    role=ArtifactRole.CAPTION_TEXT,
                    media_type="text/plain",
                    stream=BytesIO(desc.encode("utf-8")),
                ),
            ),
            metadata={"saved_index": {"desc": desc, "author": "author"}},
        )
    )


def aspect_args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "aspect-fit",
        "--archive-dir",
        str(tmp_path / "archive"),
        "--derived-dir",
        str(tmp_path / "derived"),
        "--api-key",
        "test-key",
        "--model",
        "test-model",
        *extra,
    ]


def prepare_archive(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "video-1", "Нейронки", "interface transition")
    add_packet(archive, "video-2", "Идеи", "local llm tricks")


def test_aspect_fit_cli_dry_run_writes_nothing(tmp_path: Path, capsys, monkeypatch) -> None:
    prepare_archive(tmp_path)
    monkeypatch.setattr(cli, "OpenAIChatClient", FakeChatClient)

    assert main([*aspect_args(tmp_path), "--dry-run", "--limit", "1"]) == 0
    output = json.loads(capsys.readouterr().out)

    assert output["dry_run"] is True
    assert output["items_scanned"] == 1
    assert output["processed"] == 1
    assert not (tmp_path / "derived" / "aspect-fit").exists()


def test_aspect_coverage_and_search_filter(tmp_path: Path, capsys, monkeypatch) -> None:
    prepare_archive(tmp_path)
    monkeypatch.setattr(cli, "OpenAIChatClient", FakeChatClient)
    assert main(aspect_args(tmp_path)) == 0
    fit = json.loads(capsys.readouterr().out)
    assert fit["processed"] == 2
    assert fit["per_aspect"]["ui-effects"] == 1
    assert fit["per_aspect"]["llm-feature"] == 1
    assert (tmp_path / "derived" / "aspect-fit" / "index.json").is_file()

    assert (
        main(
            [
                "aspect-coverage",
                "--archive-dir",
                str(tmp_path / "archive"),
                "--derived-dir",
                str(tmp_path / "derived"),
            ]
        )
        == 0
    )
    coverage = json.loads(capsys.readouterr().out)
    assert coverage["total_sources"] == 2
    assert coverage["tagged_sources"] == 2
    assert coverage["untagged_sources"] == 0
    per_tag = {entry["tag"]: entry for entry in coverage["per_tag"]}
    assert per_tag["ui-effects"]["high"] == 1
    assert per_tag["llm-feature"]["medium"] == 1

    base = [
        "search",
        "interface transition",
        "--archive-dir",
        str(tmp_path / "archive"),
        "--derived-dir",
        str(tmp_path / "derived"),
    ]
    assert main([*base, "--aspect", "ui-effects"]) == 0
    filtered = json.loads(capsys.readouterr().out)
    assert filtered["count"] == 1
    assert filtered["aspect"] == "ui-effects"
    assert filtered["aspect_sources"] == 1
    assert filtered["results"][0]["external_id"] == "video-1"

    assert main([*base, "--aspect", "llm-feature"]) == 0
    empty = json.loads(capsys.readouterr().out)
    assert empty["count"] == 0
    assert empty["aspect_sources"] == 1

    assert main([*base, "--aspect", "ui-effects", "--min-confidence", "high"]) == 0
    high = json.loads(capsys.readouterr().out)
    assert high["count"] == 1


def test_search_project_and_aspect_filters_intersect(tmp_path: Path, capsys, monkeypatch) -> None:
    prepare_archive(tmp_path)
    monkeypatch.setattr(cli, "OpenAIChatClient", FakeChatClient)
    assert main(aspect_args(tmp_path)) == 0
    capsys.readouterr()
    projects = tmp_path / "projects.json"
    projects.write_text(
        json.dumps(
            {
                "projects": [
                    {
                        "id": "midas",
                        "name": "MidasAI",
                        "description": "local ai harness",
                        "collections": ["Нейронки"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    assert (
        main(
            [
                "search",
                "interface transition",
                "--archive-dir",
                str(tmp_path / "archive"),
                "--derived-dir",
                str(tmp_path / "derived"),
                "--project",
                "midas",
                "--projects",
                str(projects),
                "--aspect",
                "ui-effects",
            ]
        )
        == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert output["count"] == 1

    assert (
        main(
            [
                "search",
                "interface transition",
                "--archive-dir",
                str(tmp_path / "archive"),
                "--derived-dir",
                str(tmp_path / "derived"),
                "--project",
                "midas",
                "--projects",
                str(projects),
                "--aspect",
                "llm-feature",
            ]
        )
        == 0
    )
    empty = json.loads(capsys.readouterr().out)
    assert empty["count"] == 0
