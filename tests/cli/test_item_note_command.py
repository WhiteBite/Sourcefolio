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
from sourcefolio.adapters.filesystem.item_notes import FileSystemItemNoteStore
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

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)

RESPONSE = {
    "summary": "Видео про MCP-серверы.",
    "value": "Показан сервер для агентов.",
    "topics": ["mcp", "agents"],
    "kind": "tool",
    "confidence": "high",
    "evidence": "MCP",
}


class FakeChatClient:
    calls: list[str] = []

    def __init__(self, config: object = None) -> None:
        self.config = config

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        FakeChatClient.calls.append(user_prompt)
        return json.dumps(RESPONSE, ensure_ascii=False)


def add_packet(root: Path, external_id: str, desc: str) -> str:
    return (
        ArchiveCapture(
            artifacts=FileSystemArtifactStore(root),
            packets=FileSystemSourcePacketRepository(root),
        )
        .handle(
            ArchiveCaptureCommand(
                source=SourceIdentity(
                    platform="tiktok",
                    kind=SourceKind.VIDEO,
                    external_id=external_id,
                    canonical_url=f"https://www.tiktok.com/@x/video/{external_id}",
                ),
                captured_at=NOW,
                collector=Provenance(actor_kind=ActorKind.TOOL, actor_id="test", method="test"),
                collections=(CollectionMembership(name="нейронки"),),
                artifacts=(
                    ArtifactPayload(
                        role=ArtifactRole.CAPTION_TEXT,
                        media_type="text/plain",
                        stream=BytesIO(b"caption"),
                    ),
                ),
                metadata={"saved_index": {"type": "video", "desc": desc, "author": "a"}},
            )
        )
        .packet
    ).capture_id


def arguments(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "item-note",
        "--archive-dir",
        str(tmp_path / "archive"),
        "--derived-dir",
        str(tmp_path / "derived"),
        "--collection",
        "нейронки",
        "--base-url",
        "http://localhost",
        "--api-key",
        "key",
        "--model",
        "test-model",
        *extra,
    ]


def test_item_note_cli_writes_note(tmp_path: Path, capsys, monkeypatch) -> None:
    add_packet(tmp_path / "archive", "one", "MCP для агентов")
    FakeChatClient.calls = []
    monkeypatch.setattr(cli, "OpenAIChatClient", FakeChatClient)

    assert main(arguments(tmp_path)) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["items_scanned"] == 1
    assert output["processed"] == 1
    assert output["failed"] == 0
    assert output["dry_run"] is False
    assert len(FakeChatClient.calls) == 1

    store = FileSystemItemNoteStore(tmp_path / "derived")
    notes = store.iter_all()
    assert len(notes) == 1
    assert notes[0].topics == ("mcp", "agents")


def test_item_note_cli_dry_run_skips_writes(tmp_path: Path, capsys, monkeypatch) -> None:
    add_packet(tmp_path / "archive", "one", "MCP для агентов")
    FakeChatClient.calls = []
    monkeypatch.setattr(cli, "OpenAIChatClient", FakeChatClient)

    assert main(arguments(tmp_path, "--dry-run")) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["dry_run"] is True
    assert FakeChatClient.calls == []
    assert FileSystemItemNoteStore(tmp_path / "derived").iter_all() == ()


def test_item_note_cli_writes_report(tmp_path: Path, capsys, monkeypatch) -> None:
    add_packet(tmp_path / "archive", "one", "MCP для агентов")
    monkeypatch.setattr(cli, "OpenAIChatClient", FakeChatClient)
    report_path = tmp_path / "reports" / "item-note.json"

    assert main(arguments(tmp_path, "--report", str(report_path))) == 0
    output = json.loads(capsys.readouterr().out)

    assert output["report_path"] == str(report_path.resolve())
    saved = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved["processed"] == 1
