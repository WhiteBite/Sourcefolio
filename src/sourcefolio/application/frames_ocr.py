from __future__ import annotations

import io
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import BinaryIO, Literal, Protocol

from sourcefolio.application.extraction_ports import (
    ExtractionRepository,
    TextExtractionAdapter,
)
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.ports import ArtifactStore, SourcePacketRepository
from sourcefolio.domain.extraction import (
    EvidenceLocator,
    ExtractionRecord,
    ExtractionRequest,
    LocatorKind,
)
from sourcefolio.domain.source import (
    ArtifactRef,
    ArtifactRole,
    CaptureId,
    SourceId,
    SourceKind,
    SourcePacket,
)


@dataclass(frozen=True)
class Frame:
    start_seconds: float
    end_seconds: float
    image: bytes


class FrameExtractor(Protocol):
    def extract(
        self,
        content: BinaryIO,
        *,
        interval_seconds: float,
        max_frames: int,
    ) -> tuple[Frame, ...]:
        """Return sampled video frames with their time spans."""
        ...


@dataclass(frozen=True)
class FramesOcrQuery:
    collections: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()
    limit: int | None = None
    interval_seconds: float = 5.0
    max_frames: int = 12
    concurrency: int = 1

    def __post_init__(self) -> None:
        if self.limit is not None and self.limit < 1:
            raise ValueError("limit must be at least 1")
        if self.interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        if self.max_frames < 1:
            raise ValueError("max_frames must be at least 1")
        if self.concurrency < 1:
            raise ValueError("concurrency must be at least 1")


@dataclass(frozen=True)
class FramesOcrItemResult:
    source_id: SourceId
    capture_id: CaptureId
    status: Literal["created", "skipped", "failed"]
    frames: int = 0
    records: int = 0
    error: str | None = None


@dataclass(frozen=True)
class FramesOcrReport:
    selected: int
    created: int
    skipped: int
    failed: int
    frames: int
    records: int
    results: tuple[FramesOcrItemResult, ...]


class FramesOcrRunner:
    """OCR sampled video frames into timestamped derived records."""

    def __init__(
        self,
        *,
        packets: SourcePacketRepository,
        artifacts: ArtifactStore,
        frames: FrameExtractor,
        ocr: TextExtractionAdapter,
        extractions: ExtractionRepository,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._packets = packets
        self._artifacts = artifacts
        self._frames = frames
        self._ocr = ocr
        self._extractions = extractions
        self._clock = clock or (lambda: datetime.now(UTC))

    def run(self, query: FramesOcrQuery) -> FramesOcrReport:
        selected = self._select(query)
        if query.concurrency == 1 or len(selected) <= 1:
            results = tuple(self._process(packet, query) for packet in selected)
        else:
            with ThreadPoolExecutor(max_workers=query.concurrency) as pool:
                futures = [
                    pool.submit(self._process, packet, query) for packet in selected
                ]
                results = tuple(future.result() for future in futures)
        return FramesOcrReport(
            selected=len(results),
            created=sum(item.status == "created" for item in results),
            skipped=sum(item.status == "skipped" for item in results),
            failed=sum(item.status == "failed" for item in results),
            frames=sum(item.frames for item in results),
            records=sum(item.records for item in results),
            results=results,
        )

    def _select(self, query: FramesOcrQuery) -> list[SourcePacket]:
        latest = latest_capture_per_source(self._packets.iter_packets())
        collections = {name.casefold() for name in query.collections}
        wanted = set(query.source_ids)
        selected = [
            packet
            for packet in latest.values()
            if packet.source.kind == SourceKind.VIDEO
            and (not wanted or packet.source_id in wanted)
            and (
                not collections
                or collections & {item.name.casefold() for item in packet.collections}
            )
            and _video_artifact(packet) is not None
        ]
        selected.sort(key=lambda packet: (-packet.captured_at.timestamp(), packet.capture_id))
        if query.limit is not None:
            selected = selected[: query.limit]
        return selected

    def _process(self, packet: SourcePacket, query: FramesOcrQuery) -> FramesOcrItemResult:
        video = _video_artifact(packet)
        if video is None:
            return FramesOcrItemResult(
                source_id=packet.source_id,
                capture_id=packet.capture_id,
                status="skipped",
                error="no video artifact",
            )
        try:
            self._ocr.prepare()
            with self._artifacts.open(video.artifact_id) as content:
                frames = self._frames.extract(
                    content,
                    interval_seconds=query.interval_seconds,
                    max_frames=query.max_frames,
                )
        except Exception as exc:
            return FramesOcrItemResult(
                source_id=packet.source_id,
                capture_id=packet.capture_id,
                status="failed",
                error=_reason(exc),
            )
        created = 0
        failed = 0
        for frame in frames:
            try:
                created += int(self._save_frame(packet, video, frame))
            except Exception:
                failed += 1
        if failed and not created:
            status: Literal["created", "skipped", "failed"] = "failed"
        elif created:
            status = "created"
        else:
            status = "skipped"
        return FramesOcrItemResult(
            source_id=packet.source_id,
            capture_id=packet.capture_id,
            status=status,
            frames=len(frames),
            records=created,
            error=f"{failed} frame(s) failed" if failed else None,
        )

    def _save_frame(self, packet: SourcePacket, video: ArtifactRef, frame: Frame) -> bool:
        locator = EvidenceLocator(
            kind=LocatorKind.TIMESTAMP,
            start_seconds=frame.start_seconds,
            end_seconds=frame.end_seconds,
        )
        request = ExtractionRequest(
            source_id=packet.source_id,
            capture_id=packet.capture_id,
            artifact_id=video.artifact_id,
            kind=self._ocr.kind,
            locator=locator,
            extractor=self._ocr.provenance,
            config=dict(self._ocr.config),
        )
        if self._extractions.find_by_request(request) is not None:
            return False
        output = self._ocr.extract(
            artifact=video,
            content=io.BytesIO(frame.image),
            locator=locator,
        )
        record = ExtractionRecord.create(
            request=request,
            created_at=self._clock(),
            text=output.text,
            limitations=output.limitations,
        )
        return self._extractions.save(record)


def _video_artifact(packet: SourcePacket) -> ArtifactRef | None:
    return next(
        (artifact for artifact in packet.artifacts if artifact.role == ArtifactRole.ORIGINAL_VIDEO),
        None,
    )


def _reason(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    return text[:200] or type(exc).__name__
