from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import BinaryIO, Literal, Protocol

from pydantic import JsonValue

from sourcefolio.application.extraction_ports import ExtractionRepository
from sourcefolio.application.frames_ocr import Frame
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.llm_text import extract_json_object
from sourcefolio.application.ports import ArtifactStore, SourcePacketRepository
from sourcefolio.domain.extraction import LocatorKind
from sourcefolio.domain.source import (
    ArtifactRef,
    ArtifactRole,
    CaptureId,
    SourceId,
    SourceKind,
    SourcePacket,
)
from sourcefolio.domain.visual import VisualNote

SYSTEM_PROMPT = (
    "You read one frame of a saved short video for a personal knowledge base of design "
    "and developer content. Return ONLY one JSON object, no prose and no code fences, "
    "with this exact shape: "
    '{"summary": string, "layout": string, "components": [string], "palette": [string], '
    '"typography": string, "interactions": [string], "reusable": [string], '
    '"text_quotes": [string]}. '
    "summary is one or two sentences about what the frame shows, in the language of the "
    "visible text. layout describes arrangement, spacing, hierarchy and alignment. "
    "components names the concrete pieces on screen (card, sidebar, grid, button, table). "
    "palette lists the colours you actually see with their role. typography describes the "
    "type treatment. interactions lists states or controls the viewer can act on. "
    "reusable lists design decisions another project could borrow. "
    "text_quotes copies visible text verbatim, at most 6 short lines; never invent or "
    "complete text. When the frame is not an interface, describe what it is and leave the "
    "other arrays empty."
)

_MAX_FRAMES = 8
_MAX_ATTEMPTS = 5
_RETRY_BACKOFF_CAP = 20.0
_MAX_IMAGE_BYTES = 16 * 1024**2
_MAX_ITEMS = 8
_MAX_LIST_CHARS = 240
_MAX_SUMMARY_CHARS = 600
_MAX_QUOTES = 6
_MIN_QUOTE = 3
_MAX_LIMITATIONS = 4


class VisionClient(Protocol):
    def describe(self, image: bytes, *, media_type: str, prompt: str) -> str:
        """Return the assistant message content for one image prompt."""
        ...


class VisualNoteStore(Protocol):
    def save(self, note: VisualNote) -> None: ...

    def for_frame(self, capture_id: CaptureId, frame_seconds: float) -> VisualNote | None: ...

    def for_capture(self, capture_id: CaptureId) -> tuple[VisualNote, ...]: ...

    def iter_all(self) -> tuple[VisualNote, ...]: ...


class FrameSource(Protocol):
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
class VisualNoteQuery:
    collections: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()
    limit: int | None = None
    interval_seconds: float = 5.0
    max_frames: int = _MAX_FRAMES
    concurrency: int = 1
    refresh: bool = False
    dry_run: bool = False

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
class VisualNoteItemResult:
    source_id: SourceId
    capture_id: CaptureId
    status: Literal["created", "skipped", "failed"]
    frames: int = 0
    notes: int = 0
    quotes_dropped: int = 0
    error: str | None = None


@dataclass(frozen=True)
class VisualNoteReport:
    model: str
    selected: int
    created: int
    skipped: int
    failed: int
    frames: int
    notes: int
    quotes_dropped: int
    dry_run: bool
    previews: tuple[tuple[str, str], ...]
    results: tuple[VisualNoteItemResult, ...]


def prompt_fingerprint(system_prompt: str, *, model: str) -> str:
    material = f"visual-note/v1\x00{model}\x00{system_prompt}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _truncate(text: str, limit: int) -> str:
    collapsed = " ".join(text.split())
    return collapsed[:limit]


def _as_list(value: object, limit: int = _MAX_ITEMS) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        text = _truncate(item, _MAX_LIST_CHARS)
        if text and text not in items:
            items.append(text)
        if len(items) == limit:
            break
    return tuple(items)


def _normalise(text: str) -> str:
    return " ".join(text.split()).casefold()


def _ground_quotes(
    quotes: tuple[str, ...],
    ocr_text: str,
) -> tuple[tuple[str, ...], int]:
    if not ocr_text.strip():
        return (), len(quotes)
    haystack = _normalise(ocr_text)
    kept: list[str] = []
    dropped = 0
    for quote in quotes:
        needle = _normalise(quote)
        if len(needle) >= _MIN_QUOTE and needle in haystack:
            kept.append(quote)
        else:
            dropped += 1
        if len(kept) == _MAX_QUOTES:
            break
    return tuple(kept), dropped


def _frame_ocr_text(
    extractions: ExtractionRepository | None,
    capture_id: CaptureId,
    start_seconds: float,
    end_seconds: float,
    *,
    slide: int | None = None,
) -> str:
    if extractions is None:
        return ""
    parts: list[str] = []
    for record in extractions.iter_for_capture(capture_id):
        locator = record.request.locator
        if slide is not None:
            if locator.kind != LocatorKind.SLIDE or locator.slide != slide:
                continue
            text = record.text.strip()
            if text:
                parts.append(text)
            continue
        if locator.kind != LocatorKind.TIMESTAMP:
            continue
        record_start = locator.start_seconds or 0.0
        record_end = locator.end_seconds or record_start
        if record_end <= start_seconds or record_start >= end_seconds:
            continue
        text = record.text.strip()
        if text:
            parts.append(text)
    return "\n".join(parts)


def visual_note_block(notes: tuple[VisualNote, ...], limit: int = 3) -> str:
    lines: list[str] = []
    for note in notes[:limit]:
        where = (
            f"slide {note.slide}" if note.slide is not None else f"frame {note.frame_seconds:.1f}s"
        )
        parts = [note.summary[:300]]
        if note.layout:
            parts.append(f"Layout: {note.layout[:200]}")
        if note.components:
            parts.append("Components: " + ", ".join(note.components[:6]))
        if note.typography:
            parts.append(f"Typography: {note.typography[:120]}")
        if note.reusable:
            parts.append("Reusable: " + "; ".join(note.reusable[:3]))
        lines.append(f"[{where}] " + " ".join(parts))
    return "\n".join(lines)


class VisualNoteRunner:
    def __init__(
        self,
        *,
        packets: SourcePacketRepository,
        artifacts: ArtifactStore,
        frames: FrameSource,
        vision: VisionClient,
        notes: VisualNoteStore,
        model: str,
        fallback_vision: VisionClient | None = None,
        fallback_model: str | None = None,
        extractions: ExtractionRepository | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
        retry_backoff_seconds: float = 0.5,
        progress: Callable[[int, int, str], None] | None = None,
    ) -> None:
        self._packets = packets
        self._artifacts = artifacts
        self._frames = frames
        self._vision = vision
        self._notes = notes
        self._model = model
        self._fallback_vision = fallback_vision
        self._fallback_model = fallback_model
        self._extractions = extractions
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep or time.sleep
        self._retry_backoff = retry_backoff_seconds
        self._progress = progress
        self._fingerprint = prompt_fingerprint(SYSTEM_PROMPT, model=model)

    def run(self, query: VisualNoteQuery) -> VisualNoteReport:
        selected = self._select(query)
        total = len(selected)
        if query.concurrency == 1 or query.dry_run or total <= 1:
            outcomes = [
                self._process(position, packet, query, total)
                for position, packet in enumerate(selected, start=1)
            ]
        else:
            with ThreadPoolExecutor(max_workers=query.concurrency) as pool:
                futures = [
                    pool.submit(self._process, position, packet, query, total)
                    for position, packet in enumerate(selected, start=1)
                ]
                outcomes = [future.result() for future in futures]
        results = tuple(outcome[0] for outcome in outcomes)
        previews = tuple(
            preview for outcome in outcomes for preview in outcome[1:2] if preview is not None
        )
        return VisualNoteReport(
            model=self._model,
            selected=total,
            created=sum(item.status == "created" for item in results),
            skipped=sum(item.status == "skipped" for item in results),
            failed=sum(item.status == "failed" for item in results),
            frames=sum(item.frames for item in results),
            notes=sum(item.notes for item in results),
            quotes_dropped=sum(item.quotes_dropped for item in results),
            dry_run=query.dry_run,
            previews=previews,
            results=results,
        )

    def _process(
        self,
        position: int,
        packet: SourcePacket,
        query: VisualNoteQuery,
        total: int,
    ) -> tuple[VisualNoteItemResult, tuple[str, str] | None]:
        stills, error = self._stills(packet, query)
        if error is not None:
            self._emit(position, total, "failed")
            return self._result(packet, "failed", error=error), None
        frames = stills
        if not frames:
            return self._result(packet, "skipped", error="no frames extracted"), None
        created_notes = 0
        reused = 0
        dropped_total = 0
        failures = 0
        last_error: str | None = None
        preview: tuple[str, str] | None = None
        for artifact, frame, slide in frames:
            existing = None
            if not query.refresh:
                try:
                    existing = self._notes.for_frame(packet.capture_id, frame.start_seconds)
                except Exception:
                    existing = None
            if (
                existing is not None
                and existing.model in self._accepted_models()
                and existing.prompt_fingerprint == self._fingerprint
            ):
                reused += 1
                continue
            if query.dry_run:
                if preview is None:
                    preview = (SYSTEM_PROMPT, f"frame at {frame.start_seconds:.1f}s")
                created_notes += 1
                continue
            text, used_model, describe_error = self._describe(frame)
            if text is None or used_model is None:
                failures += 1
                last_error = describe_error or last_error
                continue
            note, dropped = self._build_note(packet, artifact, frame, slide, text, used_model)
            if note is None:
                failures += 1
                continue
            self._notes.save(note)
            created_notes += 1
            dropped_total += dropped
        if failures:
            status: Literal["created", "skipped", "failed"] = "failed"
        elif created_notes:
            status = "created"
        else:
            status = "skipped"
        self._emit(position, total, status)
        return (
            self._result(
                packet,
                status,
                frames=len(frames),
                notes=created_notes + reused,
                quotes_dropped=dropped_total,
                error=(
                    f"{failures} frame(s) failed: {last_error}"
                    if failures and last_error
                    else (f"{failures} frame(s) failed" if failures else None)
                ),
            ),
            preview,
        )

    def _stills(
        self,
        packet: SourcePacket,
        query: VisualNoteQuery,
    ) -> tuple[list[tuple[ArtifactRef, Frame, int | None]], str | None]:
        video = _video_artifact(packet)
        if video is not None and packet.source.kind == SourceKind.VIDEO:
            try:
                with self._artifacts.open(video.artifact_id) as content:
                    frames = self._frames.extract(
                        content,
                        interval_seconds=query.interval_seconds,
                        max_frames=query.max_frames,
                    )
            except Exception as exc:
                return [], _reason(exc)
            return [(video, frame, None) for frame in frames], None
        images = [a for a in packet.artifacts if a.role == ArtifactRole.ORIGINAL_IMAGE]
        stills: list[tuple[ArtifactRef, Frame, int | None]] = []
        for index, image in enumerate(images[: query.max_frames], start=1):
            try:
                with self._artifacts.open(image.artifact_id) as content:
                    data = content.read(_MAX_IMAGE_BYTES + 1)
            except Exception as exc:
                return [], _reason(exc)
            if not data or len(data) > _MAX_IMAGE_BYTES:
                continue
            stills.append(
                (
                    image,
                    Frame(start_seconds=float(index), end_seconds=float(index) + 1.0, image=data),
                    index,
                )
            )
        return stills, None

    def _accepted_models(self) -> tuple[str, ...]:
        if self._fallback_model is None:
            return (self._model,)
        return (self._model, self._fallback_model)

    def _describe(self, frame: Frame) -> tuple[str | None, str | None, str | None]:
        text, error = self._attempt(self._vision, frame)
        if text is not None:
            return text, self._model, None
        if self._fallback_vision is None or self._fallback_model is None:
            return None, None, error
        fallback_text, fallback_error = self._attempt(self._fallback_vision, frame)
        if fallback_text is not None:
            return fallback_text, self._fallback_model, None
        return None, None, f"{error}; fallback {self._fallback_model}: {fallback_error}"

    def _attempt(self, client: VisionClient, frame: Frame) -> tuple[str | None, str | None]:
        error: str | None = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                return (
                    client.describe(frame.image, media_type="image/jpeg", prompt=SYSTEM_PROMPT),
                    None,
                )
            except Exception as exc:
                error = _reason(exc)
                if attempt + 1 < _MAX_ATTEMPTS:
                    self._sleep(min(self._retry_backoff * (2**attempt), _RETRY_BACKOFF_CAP))
        return None, error

    def _build_note(
        self,
        packet: SourcePacket,
        artifact: ArtifactRef,
        frame: Frame,
        slide: int | None,
        text: str,
        model: str,
    ) -> tuple[VisualNote | None, int]:
        try:
            payload = extract_json_object(text)
        except ValueError:
            return None, 0
        summary = _truncate(str(payload.get("summary") or ""), _MAX_SUMMARY_CHARS)
        if not summary:
            return None, 0
        quotes, dropped = _ground_quotes(
            _as_list(payload.get("text_quotes"), _MAX_QUOTES),
            _frame_ocr_text(
                self._extractions,
                packet.capture_id,
                frame.start_seconds,
                frame.end_seconds,
                slide=slide,
            ),
        )
        limitations: list[str] = []
        if dropped:
            limitations.append("visible text quote not found in this frame's ocr")
        if not quotes:
            limitations.append("no grounded visible text for this frame")
        note = VisualNote.create(
            source_id=packet.source_id,
            capture_id=packet.capture_id,
            artifact_id=artifact.artifact_id,
            frame_seconds=frame.start_seconds,
            slide=slide,
            model=model,
            prompt_fingerprint=self._fingerprint,
            created_at=self._clock(),
            summary=summary,
            layout=_truncate(str(payload.get("layout") or ""), _MAX_SUMMARY_CHARS),
            components=_as_list(payload.get("components")),
            palette=_as_list(payload.get("palette")),
            typography=_truncate(str(payload.get("typography") or ""), _MAX_SUMMARY_CHARS),
            interactions=_as_list(payload.get("interactions")),
            reusable=_as_list(payload.get("reusable")),
            text_quotes=quotes,
            grounded=bool(quotes),
            limitations=tuple(limitations[:_MAX_LIMITATIONS]),
        )
        return note, dropped

    def _select(self, query: VisualNoteQuery) -> list[SourcePacket]:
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
            and (
                (packet.source.kind == SourceKind.VIDEO and _video_artifact(packet) is not None)
                or (
                    packet.source.kind == SourceKind.SLIDESHOW
                    and any(a.role == ArtifactRole.ORIGINAL_IMAGE for a in packet.artifacts)
                )
            )
        ]
        selected.sort(key=lambda packet: (-packet.captured_at.timestamp(), packet.capture_id))
        if query.limit is not None:
            selected = selected[: query.limit]
        return selected

    def _emit(self, position: int, total: int, status: str) -> None:
        if self._progress is not None:
            self._progress(position, total, status)

    @staticmethod
    def _result(
        packet: SourcePacket,
        status: Literal["created", "skipped", "failed"],
        *,
        frames: int = 0,
        notes: int = 0,
        quotes_dropped: int = 0,
        error: str | None = None,
    ) -> VisualNoteItemResult:
        return VisualNoteItemResult(
            source_id=packet.source_id,
            capture_id=packet.capture_id,
            status=status,
            frames=frames,
            notes=notes,
            quotes_dropped=quotes_dropped,
            error=error,
        )


def _video_artifact(packet: SourcePacket) -> ArtifactRef | None:
    return next(
        (artifact for artifact in packet.artifacts if artifact.role == ArtifactRole.ORIGINAL_VIDEO),
        None,
    )


def _reason(exc: Exception) -> str:
    text = " ".join(str(exc).split())
    return text[:200] or type(exc).__name__


def report_to_dict(report: VisualNoteReport) -> dict[str, JsonValue]:
    return {
        "model": report.model,
        "selected": report.selected,
        "created": report.created,
        "skipped": report.skipped,
        "failed": report.failed,
        "frames": report.frames,
        "notes": report.notes,
        "quotes_dropped": report.quotes_dropped,
        "dry_run": report.dry_run,
        "results": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "status": item.status,
                "frames": item.frames,
                "notes": item.notes,
                "quotes_dropped": item.quotes_dropped,
                "error": item.error,
            }
            for item in report.results
        ],
    }
