from __future__ import annotations

import io
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from pydantic import JsonValue

from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemSourcePacketRepository,
)
from sourcefolio.adapters.filesystem.extractions import FileSystemExtractionRepository
from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.application.transcribe import (
    TranscribeQuery,
    TranscribeRunner,
    TranscriptSegment,
)
from sourcefolio.domain.common import ActorKind, Provenance
from sourcefolio.domain.extraction import ExtractionKind
from sourcefolio.domain.source import (
    ArtifactRole,
    CollectionMembership,
    SourceIdentity,
    SourceKind,
    SourcePacket,
)

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)


class FakeTranscriber:
    def __init__(
        self,
        segments: tuple[TranscriptSegment, ...],
        *,
        fail: bool = False,
        config: Mapping[str, JsonValue] | None = None,
    ) -> None:
        self._segments = segments
        self._fail = fail
        self._config = config or {"model_size": "fake"}
        self.prepared = False
        self.calls = 0

    def prepare(self) -> None:
        self.prepared = True

    @property
    def provenance(self) -> Provenance:
        return Provenance(
            actor_kind=ActorKind.TOOL,
            actor_id="fake-asr",
            method="fake",
            version="1",
        )

    @property
    def config(self) -> Mapping[str, JsonValue]:
        return self._config

    def transcribe(self, content: BinaryIO) -> tuple[TranscriptSegment, ...]:
        self.calls += 1
        if self._fail:
            raise RuntimeError("asr boom")
        return self._segments


def add_video_packet(root: Path, external_id: str) -> SourcePacket:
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
                        role=ArtifactRole.ORIGINAL_VIDEO,
                        media_type="video/mp4",
                        stream=io.BytesIO(b"fake video"),
                        original_filename="source.mp4",
                    ),
                ),
            )
        )
        .packet
    )


def runner(root: Path, transcriber: FakeTranscriber) -> TranscribeRunner:
    return TranscribeRunner(
        packets=FileSystemSourcePacketRepository(root),
        artifacts=FileSystemArtifactStore(root),
        transcriber=transcriber,
        extractions=FileSystemExtractionRepository(root / "derived"),
        clock=lambda: NOW,
    )


def test_transcribe_writes_asr_records(tmp_path: Path) -> None:
    packet = add_video_packet(tmp_path, "one")
    transcriber = FakeTranscriber(
        (
            TranscriptSegment(0.0, 8.0, "Vercel released agent-desktop"),
            TranscriptSegment(8.0, 16.0, "273 tokens instead of 4000"),
        )
    )

    report = runner(tmp_path, transcriber).run(TranscribeQuery())

    assert report.selected == 1
    assert report.created == 1
    assert report.segments == 2
    assert report.records == 2
    records = list(
        FileSystemExtractionRepository(tmp_path / "derived").iter_for_capture(packet.capture_id)
    )
    assert {record.request.kind for record in records} == {ExtractionKind.ASR_TEXT}
    assert any("273 tokens" in record.text for record in records)


def test_transcribe_is_idempotent(tmp_path: Path) -> None:
    add_video_packet(tmp_path, "one")
    transcriber = FakeTranscriber((TranscriptSegment(0.0, 5.0, "hello"),))

    first = runner(tmp_path, transcriber).run(TranscribeQuery())
    second = runner(tmp_path, transcriber).run(TranscribeQuery())

    assert first.records == 1
    assert second.records == 0
    assert second.skipped == 1


def test_transcribe_isolates_failure(tmp_path: Path) -> None:
    add_video_packet(tmp_path, "one")

    report = runner(tmp_path, FakeTranscriber((), fail=True)).run(TranscribeQuery())

    assert report.failed == 1
    assert report.records == 0
    assert report.results[0].error == "asr boom"


def test_transcribe_skips_empty_segments(tmp_path: Path) -> None:
    add_video_packet(tmp_path, "one")
    transcriber = FakeTranscriber(
        (
            TranscriptSegment(0.0, 3.0, "   "),
            TranscriptSegment(3.0, 6.0, "real words"),
        )
    )

    report = runner(tmp_path, transcriber).run(TranscribeQuery())

    assert report.segments == 2
    assert report.records == 1


def test_transcribe_keeps_records_when_config_changes(tmp_path: Path) -> None:
    packet = add_video_packet(tmp_path, "one")
    runner(tmp_path, FakeTranscriber((TranscriptSegment(0.0, 8.0, "coarse segment"),))).run(
        TranscribeQuery()
    )
    batched = FakeTranscriber(
        (TranscriptSegment(0.0, 8.0, "batched"),), config={"model_size": "fake", "batch_size": 8}
    )

    report = runner(tmp_path, batched).run(TranscribeQuery())

    assert report.records == 0
    assert report.skipped == 1
    assert batched.calls == 0
    assert report.results[0].error == "already transcribed"
    records = list(
        FileSystemExtractionRepository(tmp_path / "derived").iter_for_capture(packet.capture_id)
    )
    assert len(records) == 1
    assert records[0].text == "coarse segment"


def test_transcribe_refresh_rewrites_with_current_config(tmp_path: Path) -> None:
    packet = add_video_packet(tmp_path, "one")
    runner(tmp_path, FakeTranscriber((TranscriptSegment(0.0, 8.0, "coarse segment"),))).run(
        TranscribeQuery()
    )
    batched = FakeTranscriber(
        (TranscriptSegment(0.0, 8.0, "batched"),), config={"model_size": "fake", "batch_size": 8}
    )

    report = runner(tmp_path, batched).run(TranscribeQuery(refresh=True))

    assert batched.calls == 1
    assert report.records == 1
    assert report.created == 1
    records = list(
        FileSystemExtractionRepository(tmp_path / "derived").iter_for_capture(packet.capture_id)
    )
    assert {record.text for record in records} == {"coarse segment", "batched"}
