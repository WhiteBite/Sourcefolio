from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import BinaryIO, Literal, Protocol

from pydantic import JsonValue

from sourcefolio.application.extraction_ports import ExtractionRepository
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.ports import ArtifactStore, SourcePacketRepository
from sourcefolio.domain.common import Provenance
from sourcefolio.domain.extraction import (
    EvidenceLocator,
    ExtractionKind,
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

_MAX_SEGMENTS = 400


@dataclass(frozen=True)
class TranscriptSegment:
    start_seconds: float
    end_seconds: float
    text: str


class Transcriber(Protocol):
    def prepare(self) -> None: ...

    @property
    def provenance(self) -> Provenance: ...

    @property
    def config(self) -> Mapping[str, JsonValue]: ...

    def transcribe(self, content: BinaryIO) -> tuple[TranscriptSegment, ...]:
        """Return speech segments for one media artifact."""
        ...


@dataclass(frozen=True)
class TranscribeQuery:
    collections: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()
    limit: int | None = None
    refresh: bool = False

    def __post_init__(self) -> None:
        if self.limit is not None and self.limit < 1:
            raise ValueError("limit must be at least 1")


@dataclass(frozen=True)
class TranscribeItemResult:
    source_id: SourceId
    capture_id: CaptureId
    status: Literal["created", "skipped", "failed"]
    segments: int = 0
    records: int = 0
    error: str | None = None


@dataclass(frozen=True)
class TranscribeReport:
    selected: int
    created: int
    skipped: int
    failed: int
    segments: int
    records: int
    results: tuple[TranscribeItemResult, ...]


class TranscribeRunner:
    """Transcribe archived media into timestamped ASR derived records."""

    def __init__(
        self,
        *,
        packets: SourcePacketRepository,
        artifacts: ArtifactStore,
        transcriber: Transcriber,
        extractions: ExtractionRepository,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._packets = packets
        self._artifacts = artifacts
        self._transcriber = transcriber
        self._extractions = extractions
        self._clock = clock or (lambda: datetime.now(UTC))

    def run(self, query: TranscribeQuery) -> TranscribeReport:
        selected = self._select(query)
        results = tuple(self._process(packet, refresh=query.refresh) for packet in selected)
        return TranscribeReport(
            selected=len(results),
            created=sum(item.status == "created" for item in results),
            skipped=sum(item.status == "skipped" for item in results),
            failed=sum(item.status == "failed" for item in results),
            segments=sum(item.segments for item in results),
            records=sum(item.records for item in results),
            results=results,
        )

    def _select(self, query: TranscribeQuery) -> list[SourcePacket]:
        latest = latest_capture_per_source(self._packets.iter_packets())
        collections = {name.casefold() for name in query.collections}
        wanted = set(query.source_ids)
        selected = [
            packet
            for packet in latest.values()
            if (not wanted or packet.source_id in wanted)
            and (
                not collections
                or collections & {item.name.casefold() for item in packet.collections}
            )
            and _media_artifact(packet) is not None
        ]
        selected.sort(key=lambda packet: (-packet.captured_at.timestamp(), packet.capture_id))
        if query.limit is not None:
            selected = selected[: query.limit]
        return selected

    def _process(self, packet: SourcePacket, *, refresh: bool) -> TranscribeItemResult:
        artifact = _media_artifact(packet)
        if artifact is None:
            return TranscribeItemResult(
                source_id=packet.source_id,
                capture_id=packet.capture_id,
                status="skipped",
                error="no audio or video artifact",
            )
        if not refresh and self._has_transcript(packet.capture_id):
            return TranscribeItemResult(
                source_id=packet.source_id,
                capture_id=packet.capture_id,
                status="skipped",
                error="already transcribed",
            )
        try:
            self._transcriber.prepare()
            with self._artifacts.open(artifact.artifact_id) as content:
                segments = self._transcriber.transcribe(content)[:_MAX_SEGMENTS]
        except Exception as exc:
            return TranscribeItemResult(
                source_id=packet.source_id,
                capture_id=packet.capture_id,
                status="failed",
                error=_reason(exc),
            )
        created = 0
        failed = 0
        for segment in segments:
            if not segment.text.strip():
                continue
            try:
                created += int(self._save_segment(packet, artifact, segment))
            except Exception:
                failed += 1
        if failed and not created:
            status: Literal["created", "skipped", "failed"] = "failed"
        elif created:
            status = "created"
        else:
            status = "skipped"
        return TranscribeItemResult(
            source_id=packet.source_id,
            capture_id=packet.capture_id,
            status=status,
            segments=len(segments),
            records=created,
            error=f"{failed} segment(s) failed" if failed else None,
        )

    def _has_transcript(self, capture_id: CaptureId) -> bool:
        return any(
            record.request.kind == ExtractionKind.ASR_TEXT
            for record in self._extractions.iter_for_capture(capture_id)
        )

    def _save_segment(
        self,
        packet: SourcePacket,
        artifact: ArtifactRef,
        segment: TranscriptSegment,
    ) -> bool:
        locator = EvidenceLocator(
            kind=LocatorKind.TIMESTAMP,
            start_seconds=segment.start_seconds,
            end_seconds=max(segment.end_seconds, segment.start_seconds),
        )
        request = ExtractionRequest(
            source_id=packet.source_id,
            capture_id=packet.capture_id,
            artifact_id=artifact.artifact_id,
            kind=ExtractionKind.ASR_TEXT,
            locator=locator,
            extractor=self._transcriber.provenance,
            config=dict(self._transcriber.config),
        )
        if self._extractions.find_by_request(request) is not None:
            return False
        record = ExtractionRecord.create(
            request=request,
            created_at=self._clock(),
            text=" ".join(segment.text.split()),
            limitations=(),
        )
        return self._extractions.save(record)


def _media_artifact(packet: SourcePacket) -> ArtifactRef | None:
    if packet.source.kind == SourceKind.SLIDESHOW:
        return None
    return next(
        (
            artifact
            for artifact in packet.artifacts
            if artifact.role in {ArtifactRole.ORIGINAL_VIDEO, ArtifactRole.ORIGINAL_AUDIO}
        ),
        None,
    )


def _reason(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    return text[:200] or type(exc).__name__
