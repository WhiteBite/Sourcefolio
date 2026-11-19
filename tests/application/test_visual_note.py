from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path

from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemSourcePacketRepository,
)
from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.application.extraction_ports import ExtractionRepository
from sourcefolio.application.frames_ocr import Frame
from sourcefolio.application.visual_note import VisualNoteQuery, VisualNoteRunner
from sourcefolio.domain.common import ActorKind, Provenance
from sourcefolio.domain.extraction import LocatorKind
from sourcefolio.domain.source import (
    ArtifactRole,
    CaptureId,
    CollectionMembership,
    SourceIdentity,
    SourceKind,
    SourcePacket,
)
from sourcefolio.domain.visual import VisualNote

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)

READING = {
    "summary": "Панель с карточками и боковым меню.",
    "layout": "Две колонки, узкий сайдбар слева.",
    "components": ["sidebar", "card", "toolbar"],
    "palette": ["белый фон", "синий акцент"],
    "typography": "sans-serif, крупный заголовок",
    "interactions": ["наведение на карточку"],
    "reusable": ["узкий сайдбар с иконками"],
}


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
                collections=(CollectionMembership(name="design"),),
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


class _Locator:
    def __init__(self, start: float, end: float) -> None:
        self.kind = LocatorKind.TIMESTAMP
        self.start_seconds = start
        self.end_seconds = end


class _Request:
    def __init__(self, start: float, end: float) -> None:
        self.locator = _Locator(start, end)


class _Record:
    def __init__(self, text: str, start: float, end: float) -> None:
        self.text = text
        self.request = _Request(start, end)


class FakeExtractions:
    def __init__(self, records: list[_Record]) -> None:
        self._records = records

    def iter_for_capture(self, capture_id: CaptureId) -> object:
        return iter(self._records)


class FakeFrames:
    def __init__(self, frames: tuple[Frame, ...], *, fail: bool = False) -> None:
        self._frames = frames
        self._fail = fail
        self.calls = 0

    def extract(
        self, content: io.BytesIO, *, interval_seconds: float, max_frames: int
    ) -> tuple[Frame, ...]:
        self.calls += 1
        if self._fail:
            raise RuntimeError("ffmpeg boom")
        return self._frames[:max_frames]


class FakeVision:
    def __init__(self, payload: dict[str, object] | None = None, *, fail: bool = False) -> None:
        self._payload = payload or READING
        self._fail = fail
        self.calls = 0

    def describe(self, image: bytes, *, media_type: str, prompt: str) -> str:
        self.calls += 1
        if self._fail:
            raise RuntimeError("vision boom")
        return json.dumps(self._payload, ensure_ascii=False)


class FakeStore:
    def __init__(self) -> None:
        self.saved: list[VisualNote] = []

    def save(self, note: VisualNote) -> None:
        self.saved.append(note)

    def for_frame(self, capture_id: CaptureId, frame_seconds: float) -> VisualNote | None:
        for note in reversed(self.saved):
            if note.capture_id == capture_id and abs(note.frame_seconds - frame_seconds) < 0.05:
                return note
        return None

    def iter_all(self) -> tuple[VisualNote, ...]:
        return tuple(self.saved)


def runner(
    root: Path,
    vision: FakeVision,
    frames: FakeFrames,
    store: FakeStore,
    *,
    extractions: ExtractionRepository | None = None,
) -> VisualNoteRunner:
    return VisualNoteRunner(
        packets=FileSystemSourcePacketRepository(root),
        artifacts=FileSystemArtifactStore(root),
        frames=frames,
        vision=vision,
        notes=store,
        model="fake-vision",
        extractions=extractions if extractions is not None else FakeExtractions([]),
        clock=lambda: NOW,
        sleep=lambda _seconds: None,
    )


def test_visual_note_reads_frames_and_grounds_text(tmp_path: Path) -> None:
    packet = add_video_packet(tmp_path, "one")
    payload = dict(READING, text_quotes=["Alpha Tool", "invented headline"])
    vision = FakeVision(payload)
    frames = FakeFrames((Frame(0.0, 5.0, b"jpeg-1"), Frame(5.0, 10.0, b"jpeg-2")))
    store = FakeStore()
    extractions = FakeExtractions(
        [_Record("Alpha Tool panel", 0.0, 5.0), _Record("photo", 5.0, 10.0)]
    )

    report = runner(tmp_path, vision, frames, store, extractions=extractions).run(
        VisualNoteQuery(collections=("design",))
    )

    assert vision.calls == 2
    assert report.created == 1
    assert report.notes == 2
    assert report.quotes_dropped == 3
    assert store.saved[0].text_quotes == ("Alpha Tool",)
    assert store.saved[0].grounded is True
    assert store.saved[1].text_quotes == ()
    assert store.saved[1].grounded is False
    assert "no grounded visible text for this frame" in store.saved[1].limitations
    assert store.saved[0].layout == READING["layout"]
    assert store.saved[0].source_id == packet.source_id


def test_visual_note_skips_frames_already_read(tmp_path: Path) -> None:
    add_video_packet(tmp_path, "one")
    vision = FakeVision()
    frames = FakeFrames((Frame(0.0, 5.0, b"jpeg-1"),))
    store = FakeStore()
    runner(tmp_path, vision, frames, store).run(VisualNoteQuery(collections=("design",)))

    second = runner(tmp_path, vision, frames, store).run(VisualNoteQuery(collections=("design",)))

    assert vision.calls == 1
    assert second.skipped == 1
    assert len(store.saved) == 1


def test_visual_note_isolates_vision_failure(tmp_path: Path) -> None:
    add_video_packet(tmp_path, "one")
    vision = FakeVision(fail=True)
    frames = FakeFrames((Frame(0.0, 5.0, b"jpeg-1"),))
    store = FakeStore()

    report = runner(tmp_path, vision, frames, store).run(VisualNoteQuery(collections=("design",)))

    assert report.failed == 1
    assert store.saved == []
    assert report.results[0].error == "1 frame(s) failed: vision boom"


def test_visual_note_skips_sources_without_video(tmp_path: Path) -> None:
    add_video_packet(tmp_path, "one")

    report = runner(tmp_path, FakeVision(), FakeFrames(()), FakeStore()).run(
        VisualNoteQuery(collections=("missing",))
    )

    assert report.selected == 0


class _SlideLocator:
    def __init__(self, slide: int) -> None:
        self.kind = LocatorKind.SLIDE
        self.slide = slide


class _SlideRequest:
    def __init__(self, slide: int) -> None:
        self.locator = _SlideLocator(slide)


class _SlideRecord:
    def __init__(self, text: str, slide: int) -> None:
        self.text = text
        self.request = _SlideRequest(slide)


def add_slideshow_packet(root: Path, external_id: str) -> SourcePacket:
    return (
        ArchiveCapture(
            artifacts=FileSystemArtifactStore(root),
            packets=FileSystemSourcePacketRepository(root),
        )
        .handle(
            ArchiveCaptureCommand(
                source=SourceIdentity(
                    platform="tiktok",
                    kind=SourceKind.SLIDESHOW,
                    external_id=external_id,
                    canonical_url=f"https://www.tiktok.com/@x/photo/{external_id}",
                ),
                captured_at=NOW,
                collector=Provenance(actor_kind=ActorKind.TOOL, actor_id="test", method="test"),
                collections=(CollectionMembership(name="design"),),
                artifacts=(
                    ArtifactPayload(
                        role=ArtifactRole.ORIGINAL_IMAGE,
                        media_type="image/jpeg",
                        stream=io.BytesIO(b"jpeg-one"),
                    ),
                    ArtifactPayload(
                        role=ArtifactRole.ORIGINAL_IMAGE,
                        media_type="image/jpeg",
                        stream=io.BytesIO(b"jpeg-two"),
                    ),
                ),
            )
        )
        .packet
    )


def test_visual_note_reads_slideshow_images(tmp_path: Path) -> None:
    packet = add_slideshow_packet(tmp_path, "slides")
    payload = dict(READING, text_quotes=["Slide headline", "made up line"])
    vision = FakeVision(payload)
    frames = FakeFrames(())
    store = FakeStore()
    extractions = FakeExtractions([_SlideRecord("Slide headline top", 1)])

    report = runner(tmp_path, vision, frames, store, extractions=extractions).run(
        VisualNoteQuery(collections=("design",))
    )

    assert frames.calls == 0
    assert report.notes == 2
    assert [note.slide for note in store.saved] == [1, 2]
    assert store.saved[0].text_quotes == ("Slide headline",)
    assert store.saved[0].grounded is True
    assert store.saved[1].text_quotes == ()
    assert store.saved[1].grounded is False
    assert store.saved[0].artifact_id != store.saved[1].artifact_id
    assert store.saved[0].capture_id == packet.capture_id


def _fallback_runner(
    root: Path,
    primary: FakeVision,
    fallback: FakeVision | None,
    frames: FakeFrames,
    store: FakeStore,
) -> VisualNoteRunner:
    return VisualNoteRunner(
        packets=FileSystemSourcePacketRepository(root),
        artifacts=FileSystemArtifactStore(root),
        frames=frames,
        vision=primary,
        notes=store,
        model="primary-model",
        fallback_vision=fallback,
        fallback_model="fallback-model" if fallback is not None else None,
        clock=lambda: NOW,
        sleep=lambda _seconds: None,
    )


def test_visual_note_falls_back_to_a_second_model(tmp_path: Path) -> None:
    add_video_packet(tmp_path, "one")
    primary = FakeVision(fail=True)
    fallback = FakeVision()
    frames = FakeFrames((Frame(0.0, 5.0, b"jpeg-1"),))
    store = FakeStore()
    instance = _fallback_runner(tmp_path, primary, fallback, frames, store)

    report = instance.run(VisualNoteQuery(collections=("design",)))

    assert report.created == 1
    assert report.failed == 0
    assert store.saved[0].model == "fallback-model"
    assert fallback.calls == 1

    again = instance.run(VisualNoteQuery(collections=("design",)))

    assert again.skipped == 1
    assert fallback.calls == 1


def test_visual_note_reports_both_models_failing(tmp_path: Path) -> None:
    add_video_packet(tmp_path, "one")
    primary = FakeVision(fail=True)
    fallback = FakeVision(fail=True)
    frames = FakeFrames((Frame(0.0, 5.0, b"jpeg-1"),))
    store = FakeStore()

    report = _fallback_runner(tmp_path, primary, fallback, frames, store).run(
        VisualNoteQuery(collections=("design",))
    )

    assert report.failed == 1
    assert store.saved == []
    assert "fallback fallback-model" in (report.results[0].error or "")
