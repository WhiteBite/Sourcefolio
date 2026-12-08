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
from sourcefolio.domain.source import ArtifactRole, SourceIdentity, SourceKind

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


def add_packet(root: Path, external_id: str, title: str) -> None:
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
            artifacts=(
                ArtifactPayload(
                    role=ArtifactRole.CAPTION_TEXT,
                    media_type="text/plain",
                    stream=BytesIO(b"caption"),
                ),
            ),
            title=title,
        )
    )


def test_dedup_candidates_reports_same_title(tmp_path: Path, capsys) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "video-1", "Great movie recommendation number one")
    add_packet(archive, "video-2", "great movie recommendation number one")
    add_packet(archive, "video-3", "completely different content here")

    assert main(["dedup-candidates", "--archive-dir", str(archive)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["sources_scanned"] == 3
    assert len(report["candidates"]) == 1
    candidate = report["candidates"][0]
    assert candidate["reason"] == "same_title"
    assert len(candidate["source_ids"]) == 2


def test_dedup_candidates_empty_archive(tmp_path: Path, capsys) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()

    assert main(["dedup-candidates", "--archive-dir", str(archive)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["sources_scanned"] == 0
    assert report["candidates"] == []


def test_merge_record_and_list(tmp_path: Path, capsys) -> None:
    vault = tmp_path / "vault"
    arguments = [
        "merge-record",
        "--vault",
        str(vault),
        "--canonical",
        "src_canonical",
        "--merged",
        "src_dup_one",
        "--merged",
        "src_dup_two",
        "--reason",
        "same movie clips",
        "--date",
        "2026-12-07",
    ]

    assert main(arguments) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["created"] is True
    assert first["merges_root"] == str((vault / "merges").resolve())
    note = vault / "merges" / first["path"]
    assert note.is_file()
    assert "user_outcome" in note.read_text(encoding="utf-8")

    assert main(arguments) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["created"] is False

    assert main(["merge-list", "--vault", str(vault)]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["count"] == 1
    assert listing["merges"][0]["canonical"] == "src_canonical"
    assert listing["canonical_map"]["src_dup_one"] == "src_canonical"
    assert listing["canonical_map"]["src_dup_two"] == "src_canonical"


def test_merge_record_rejects_self_merge(tmp_path: Path, capsys) -> None:
    vault = tmp_path / "vault"
    rc = main(
        [
            "merge-record",
            "--vault",
            str(vault),
            "--canonical",
            "src_same",
            "--merged",
            "src_same",
            "--reason",
            "bad merge",
        ]
    )
    assert rc == 2
    output = json.loads(capsys.readouterr().out)
    assert "canonical" in output["error"]
