from __future__ import annotations

import json
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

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
                    stream=BytesIO(b"caption"),
                ),
            ),
            metadata={"saved_index": {"desc": desc, "author": "author"}},
        )
    )


def write_projects(root: Path) -> Path:
    path = root / "projects.json"
    path.write_text(
        json.dumps(
            {
                "projects": [
                    {
                        "id": "midas",
                        "name": "MidasAI",
                        "description": "local ai harness",
                        "collections": ["Нейронки"],
                    },
                    {
                        "id": "mafiin",
                        "name": "Mafiin",
                        "description": "dating app",
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def test_classify_coverage_counts_collection_signal(tmp_path: Path, capsys) -> None:
    archive = tmp_path / "archive"
    projects = write_projects(tmp_path)
    add_packet(archive, "video-1", "Нейронки", "local llm tricks")
    add_packet(archive, "video-2", "Фильмы", "movie night pick")

    assert (
        main(
            [
                "classify-coverage",
                "--archive-dir",
                str(archive),
                "--projects",
                str(projects),
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["total_sources"] == 2
    assert report["classified_sources"] == 1
    assert report["unclassified_sources"] == 1
    per_project = {entry["project_id"]: entry for entry in report["per_project"]}
    assert per_project["midas"]["medium"] == 1
    assert per_project["mafiin"]["medium"] == 0


def test_search_project_filter_narrows_results(tmp_path: Path, capsys) -> None:
    archive = tmp_path / "archive"
    derived = tmp_path / "derived"
    projects = write_projects(tmp_path)
    add_packet(archive, "video-1", "Нейронки", "local llm tricks")
    add_packet(archive, "video-2", "Фильмы", "local llm tricks in movies")

    base = [
        "search",
        "local llm",
        "--archive-dir",
        str(archive),
        "--derived-dir",
        str(derived),
    ]
    assert main(base) == 0
    unfiltered = json.loads(capsys.readouterr().out)
    assert unfiltered["count"] == 2

    assert main([*base, "--project", "midas", "--projects", str(projects)]) == 0
    filtered = json.loads(capsys.readouterr().out)
    assert filtered["count"] == 1
    assert filtered["project_sources"] == 1
    assert filtered["results"][0]["collections"] == ["Нейронки"]

    assert main([*base, "--project", "mafiin", "--projects", str(projects)]) == 0
    empty = json.loads(capsys.readouterr().out)
    assert empty["count"] == 0
    assert empty["project_sources"] == 0
