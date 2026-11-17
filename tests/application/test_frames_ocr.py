from __future__ import annotations

import io
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Literal

from pydantic import JsonValue

from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemSourcePacketRepository,
)
from sourcefolio.adapters.filesystem.extractions import FileSystemExtractionRepository
from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.application.extraction_types import ExtractedText
from sourcefolio.application.frames_ocr import Frame, FramesOcrQuery, FramesOcrRunner
from sourcefolio.domain.common import ActorKind, Provenance
from sourcefolio.domain.extraction import LocatorKind
from sourcefolio.domain.source import (
    ArtifactRef,
    ArtifactRole,
    CollectionMembership,
    SourceIdentity,
    SourceKind,
    SourcePacket,
)

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)


class FakeFrameExtractor:
    def __init__(self, frames: tuple[Frame, ...]) -> None:
        self._frames = frames

    def extract(
        self,
        content: BinaryIO,
        *,
        interval_seconds: float,
        max_frames: int,
    ) -> tuple[Frame, ...]:
        return self._frames[:max_frames]


class FakeOcrAdapter:
    def __init__(self, texts: dict[float, str]) -> None:
        self._texts = texts

    @property
    def kind(self) -> Literal["ocr_text"]:
        return "ocr_text"

    @property
    def provenance(self) -> Provenance:
        return Provenance(actor_kind=ActorKind.TOOL, actor_id="fake-ocr", method="fake")

    @property
    def config(self) -> Mapping[str, JsonValue]:
        return {"language": "eng"}

    def prepare(self) -> None:
        return None

    def extract(
        self,
        *,
        artifact: ArtifactRef,
        content: BinaryIO,
        locator: object,
    ) -> ExtractedText:
        return ExtractedText(text=self._texts.get(locator.start_seconds, ""), limitations=())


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


def runner(root: Path, frames: FakeFrameExtractor, ocr: FakeOcrAdapter) -> FramesOcrRunner:
    return FramesOcrRunner(
        packets=FileSystemSourcePacketRepository(root),
        artifacts=FileSystemArtifactStore(root),
        frames=frames,
        ocr=ocr,
        extractions=FileSystemExtractionRepository(root / "derived"),
        clock=lambda: NOW,
    )


def test_frames_ocr_writes_timestamped_records(tmp_path: Path) -> None:
    packet = add_video_packet(tmp_path, "one")
    frames = FakeFrameExtractor(
        (
            Frame(start_seconds=0.0, end_seconds=4.0, image=b"frame-1"),
            Frame(start_seconds=4.0, end_seconds=8.0, image=b"frame-2"),
        )
    )
    ocr = FakeOcrAdapter({0.0: "agent-desktop snapshot", 4.0: "npm i -g agent-desktop"})

    report = runner(tmp_path, frames, ocr).run(FramesOcrQuery())

    assert report.selected == 1
    assert report.created == 1
    assert report.frames == 2
    assert report.records == 2
    records = list(
        FileSystemExtractionRepository(tmp_path / "derived").iter_for_capture(packet.capture_id)
    )
    assert len(records) == 2
    starts = sorted(record.request.locator.start_seconds for record in records)
    assert starts == [0.0, 4.0]
    assert all(record.request.locator.kind == LocatorKind.TIMESTAMP for record in records)
    assert any("npm i -g agent-desktop" in record.text for record in records)


def test_frames_ocr_is_idempotent_on_rerun(tmp_path: Path) -> None:
    add_video_packet(tmp_path, "one")
    frames = FakeFrameExtractor((Frame(start_seconds=0.0, end_seconds=4.0, image=b"frame-1"),))
    ocr = FakeOcrAdapter({0.0: "text"})

    first = runner(tmp_path, frames, ocr).run(FramesOcrQuery())
    second = runner(tmp_path, frames, ocr).run(FramesOcrQuery())

    assert first.records == 1
    assert second.records == 0
    assert second.skipped == 1


def test_frames_ocr_reports_failed_frame_isolation(tmp_path: Path) -> None:
    add_video_packet(tmp_path, "one")

    class ExplodingOcr(FakeOcrAdapter):
        def extract(
            self,
            *,
            artifact: ArtifactRef,
            content: BinaryIO,
            locator: object,
        ) -> ExtractedText:
            raise RuntimeError("ocr boom")

    frames = FakeFrameExtractor(
        (
            Frame(start_seconds=0.0, end_seconds=4.0, image=b"frame-1"),
            Frame(start_seconds=4.0, end_seconds=8.0, image=b"frame-2"),
        )
    )

    report = runner(tmp_path, frames, ExplodingOcr({})).run(FramesOcrQuery())

    assert report.failed == 1
    assert report.records == 0
    assert "frame(s) failed" in (report.results[0].error or "")


def test_frames_ocr_respects_source_filter(tmp_path: Path) -> None:
    first = add_video_packet(tmp_path, "one")
    add_video_packet(tmp_path, "two")
    frames = FakeFrameExtractor((Frame(start_seconds=0.0, end_seconds=4.0, image=b"frame-1"),))
    ocr = FakeOcrAdapter({0.0: "text"})

    report = runner(tmp_path, frames, ocr).run(FramesOcrQuery(source_ids=(first.source_id,)))

    assert report.selected == 1
    assert report.results[0].source_id == first.source_id


def test_frames_ocr_runs_with_concurrency(tmp_path: Path) -> None:
    for index in range(3):
        add_video_packet(tmp_path, f"video-{index}")
    frames = FakeFrameExtractor((Frame(start_seconds=0.0, end_seconds=4.0, image=b"f"),))
    ocr = FakeOcrAdapter({0.0: "text"})

    report = runner(tmp_path, frames, ocr).run(FramesOcrQuery(concurrency=3))

    assert report.selected == 3
    assert report.created == 3
    assert {item.source_id for item in report.results} == {
        packet.source_id
        for packet in FileSystemSourcePacketRepository(tmp_path).iter_packets()
    }
