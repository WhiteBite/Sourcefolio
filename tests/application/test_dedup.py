from __future__ import annotations

from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest

from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemHumanNoteStore,
    FileSystemSourcePacketRepository,
)
from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.application.dedup import (
    DedupCandidate,
    DedupDetector,
    DedupReason,
    MergeDraft,
    MergeLog,
    MergeRecorder,
)
from sourcefolio.domain.common import ActorKind, Provenance
from sourcefolio.domain.source import (
    ArtifactRole,
    CollectionMembership,
    SourceIdentity,
    SourceKind,
    SourcePacket,
)

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


def add_packet(
    root: Path,
    external_id: str,
    *,
    title: str | None = None,
    desc: str = "текст",
    captured_at: datetime = NOW,
) -> SourcePacket:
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
                captured_at=captured_at,
                collector=Provenance(actor_kind=ActorKind.TOOL, actor_id="test", method="test"),
                title=title,
                collections=(CollectionMembership(name="Нейронки"),),
                artifacts=(
                    ArtifactPayload(
                        role=ArtifactRole.CAPTION_TEXT,
                        media_type="text/plain",
                        stream=BytesIO(b"caption"),
                    ),
                ),
                metadata={"saved_index": {"author": "author", "desc": desc}},
            )
        )
        .packet
    )


def detector(root: Path, works: dict[str, str] | None = None) -> DedupDetector:
    return DedupDetector(packets=FileSystemSourcePacketRepository(root), works=works)


def test_same_title_groups_sources(tmp_path: Path) -> None:
    first = add_packet(tmp_path, "one", title="Властелин колец: Братство кольца")
    second = add_packet(tmp_path, "two", title="  властелин КОЛЕЦ: братство кольца ")
    add_packet(tmp_path, "three", title="Совсем другой фильм про кольца")

    report = detector(tmp_path).detect()

    exact = [item for item in report.candidates if item.reason == DedupReason.SAME_TITLE]
    assert len(exact) == 1
    assert exact[0].source_ids == tuple(sorted([first.source_id, second.source_id]))
    assert exact[0].similarity == 1.0
    assert report.sources_scanned == 3


def test_similar_title_pairs_detected(tmp_path: Path) -> None:
    first = add_packet(tmp_path, "one", title="Властелин колец Братство кольца 2001")
    second = add_packet(tmp_path, "two", title="Властелин колец Братство кольца 2003")
    add_packet(tmp_path, "three", title="Хроники Нарнии лев ведьма шкаф")

    report = detector(tmp_path).detect()

    similar = [item for item in report.candidates if item.reason == DedupReason.SIMILAR_TITLE]
    assert len(similar) == 1
    assert similar[0].source_ids == tuple(sorted([first.source_id, second.source_id]))
    assert 0.85 <= similar[0].similarity < 1.0


def test_dissimilar_titles_not_reported(tmp_path: Path) -> None:
    add_packet(tmp_path, "one", title="Властелин колец Братство кольца")
    add_packet(tmp_path, "two", title="Хроники Нарнии лев ведьма шкаф")

    report = detector(tmp_path).detect()

    assert report.candidates == ()


def test_shared_repository_groups_sources(tmp_path: Path) -> None:
    first = add_packet(tmp_path, "one", desc="see https://github.com/owner/repo")
    second = add_packet(tmp_path, "two", desc="mirror github.com/OWNER/repo.git and more")
    add_packet(tmp_path, "three", desc="no links here")

    report = detector(tmp_path).detect()

    shared = [item for item in report.candidates if item.reason == DedupReason.SHARED_REPOSITORY]
    assert len(shared) == 1
    assert shared[0].source_ids == tuple(sorted([first.source_id, second.source_id]))
    assert shared[0].detail == "https://github.com/owner/repo"


def test_shared_work_uses_injected_titles(tmp_path: Path) -> None:
    first = add_packet(tmp_path, "one", title="random caption one")
    second = add_packet(tmp_path, "two", title="random caption two")
    works = {
        first.source_id: "Властелин колец",
        second.source_id: "властелин кОЛЕЦ",
    }

    report = detector(tmp_path, works=works).detect()

    shared = [item for item in report.candidates if item.reason == DedupReason.SHARED_WORK]
    assert len(shared) == 1
    assert shared[0].source_ids == tuple(sorted([first.source_id, second.source_id]))


def test_detection_is_deterministic_across_runs(tmp_path: Path) -> None:
    add_packet(tmp_path, "one", title="Властелин колец Братство кольца 2001")
    add_packet(tmp_path, "two", title="Властелин колец Братство кольца 2003")
    add_packet(tmp_path, "three", desc="see https://github.com/owner/repo")
    add_packet(tmp_path, "four", desc="mirror github.com/owner/repo")

    first_report = detector(tmp_path).detect()
    second_report = detector(tmp_path).detect()

    assert first_report == second_report


def test_recapture_same_source_is_not_a_duplicate(tmp_path: Path) -> None:
    add_packet(tmp_path, "one", title="Властелин колец Братство кольца")
    add_packet(
        tmp_path,
        "one",
        title="Властелин колец Братство кольца",
        captured_at=datetime(2026, 11, 4, 12, 0, tzinfo=UTC),
    )

    report = detector(tmp_path).detect()

    assert report.sources_scanned == 1
    assert report.candidates == ()


def test_short_or_missing_titles_ignored(tmp_path: Path) -> None:
    add_packet(tmp_path, "one", title="abc")
    add_packet(tmp_path, "two", title="abc")
    add_packet(tmp_path, "three")

    report = detector(tmp_path).detect()

    assert report.candidates == ()


def test_candidate_validation() -> None:
    with pytest.raises(ValueError):
        DedupCandidate(
            source_ids=("src_one",),
            reason=DedupReason.SAME_TITLE,
            similarity=1.0,
            detail="x",
        )
    with pytest.raises(ValueError):
        DedupCandidate(
            source_ids=("src_b", "src_a"),
            reason=DedupReason.SAME_TITLE,
            similarity=1.0,
            detail="x",
        )
    with pytest.raises(ValueError):
        DedupCandidate(
            source_ids=("src_a", "src_b"),
            reason=DedupReason.SAME_TITLE,
            similarity=1.5,
            detail="x",
        )
    with pytest.raises(ValueError):
        DedupDetector(
            packets=FileSystemSourcePacketRepository(Path("unused")),
            similarity_threshold=0.0,
        )


def test_merge_record_creates_then_preserves(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    recorder = MergeRecorder(notes=FileSystemHumanNoteStore(vault / "merges"))
    canonical = "src_" + "a" * 64
    merged = ("src_" + "b" * 64, "src_" + "c" * 64)
    draft = MergeDraft(
        canonical=canonical,
        merged=merged,
        reason="Один и тот же фильм в двух коллекциях.",
        date="2026-11-08",
    )

    assert recorder.record(draft) is True
    paths = list((vault / "merges").glob("*.md"))
    assert len(paths) == 1
    content = paths[0].read_text(encoding="utf-8")
    assert "type: merge" in content
    assert "provenance: user_outcome" in content
    assert "Один и тот же фильм" in content

    paths[0].write_text("human edit", encoding="utf-8")
    assert recorder.record(draft) is False
    assert paths[0].read_bytes() == b"human edit"


def test_merge_log_reads_records_and_resolves_canonical(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    recorder = MergeRecorder(notes=FileSystemHumanNoteStore(vault / "merges"))
    canonical = "src_" + "a" * 64
    first_merged = "src_" + "b" * 64
    second_merged = "src_" + "c" * 64
    recorder.record(
        MergeDraft(
            canonical=canonical,
            merged=(first_merged,),
            reason="same film",
            date="2026-11-08",
        )
    )
    recorder.record(
        MergeDraft(
            canonical=canonical,
            merged=(second_merged,),
            reason="same film again",
            date="2026-11-09",
        )
    )

    log = MergeLog(notes=FileSystemHumanNoteStore(vault), note_prefix="merges")
    records = log.records()

    assert len(records) == 2
    assert records[0].date < records[1].date
    assert all(record.canonical == canonical for record in records)
    assert records[0].reason == "same film"

    mapping = log.canonical_map()
    assert mapping[first_merged] == canonical
    assert mapping[second_merged] == canonical
    assert log.resolve(first_merged) == canonical
    assert log.resolve(canonical) == canonical
    assert log.resolve("src_" + "f" * 64) == "src_" + "f" * 64


def test_merge_log_ignores_non_merge_notes(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    merges = vault / "merges"
    merges.mkdir(parents=True)
    (merges / "stray.md").write_text(
        "---\ndate: 2026-11-08\ntitle: Stray\n---\n",
        encoding="utf-8",
    )

    log = MergeLog(notes=FileSystemHumanNoteStore(vault), note_prefix="merges")
    assert log.records() == ()


def test_merge_draft_validation() -> None:
    canonical = "src_" + "a" * 64
    with pytest.raises(ValueError):
        MergeDraft(canonical="", merged=("x",), reason="r", date="2026-11-08")
    with pytest.raises(ValueError):
        MergeDraft(canonical=canonical, merged=(), reason="r", date="2026-11-08")
    with pytest.raises(ValueError):
        MergeDraft(canonical=canonical, merged=(canonical,), reason="r", date="2026-11-08")
    with pytest.raises(ValueError):
        MergeDraft(canonical=canonical, merged=("x", "x"), reason="r", date="2026-11-08")
    with pytest.raises(ValueError):
        MergeDraft(canonical=canonical, merged=("x",), reason=" ", date="2026-11-08")
