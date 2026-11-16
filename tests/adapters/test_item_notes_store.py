from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sourcefolio.adapters.filesystem.item_notes import FileSystemItemNoteStore
from sourcefolio.application.item_note import ItemNote

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


def note(
    capture_id: str,
    *,
    source_id: str = "src_one",
    summary: str = "summary",
    topics: tuple[str, ...] = ("agents",),
    created_at: datetime = NOW,
) -> ItemNote:
    return ItemNote(
        source_id=source_id,
        capture_id=capture_id,
        model="test-model",
        prompt_fingerprint="abc123",
        created_at=created_at,
        summary=summary,
        value="",
        topics=topics,
        kind="tool",
        confidence="high",
    )


def test_save_and_load_round_trip(tmp_path: Path) -> None:
    store = FileSystemItemNoteStore(tmp_path)

    store.save(note("cap_one", topics=("agents", "mcp")))
    loaded = store.for_capture("cap_one")

    assert loaded is not None
    assert loaded.capture_id == "cap_one"
    assert loaded.topics == ("agents", "mcp")
    assert loaded.model == "test-model"


def test_save_is_idempotent_for_same_content(tmp_path: Path) -> None:
    store = FileSystemItemNoteStore(tmp_path)

    store.save(note("cap_one"))
    store.save(note("cap_one"))

    files = list((tmp_path / "item-notes").rglob("*.json"))
    assert len(files) == 1


def test_for_capture_returns_newest_note(tmp_path: Path) -> None:
    store = FileSystemItemNoteStore(tmp_path)
    older = note("cap_one", summary="old", created_at=NOW)
    newer = note("cap_one", summary="new", created_at=NOW + timedelta(hours=1))

    store.save(older)
    store.save(newer)

    loaded = store.for_capture("cap_one")
    assert loaded is not None
    assert loaded.summary == "new"
    assert len(list((tmp_path / "item-notes").rglob("*.json"))) == 2


def test_iter_all_keeps_one_note_per_capture(tmp_path: Path) -> None:
    store = FileSystemItemNoteStore(tmp_path)
    store.save(note("cap_one", source_id="src_a", summary="old", created_at=NOW))
    store.save(
        note("cap_one", source_id="src_a", summary="new", created_at=NOW + timedelta(minutes=1))
    )
    store.save(note("cap_two", source_id="src_b", summary="other"))

    notes = store.iter_all()

    assert len(notes) == 2
    by_capture = {item.capture_id: item for item in notes}
    assert by_capture["cap_one"].summary == "new"
    assert by_capture["cap_two"].source_id == "src_b"


def test_corrupt_note_is_ignored(tmp_path: Path) -> None:
    store = FileSystemItemNoteStore(tmp_path)
    store.save(note("cap_one"))
    corrupt = tmp_path / "item-notes" / "src_one" / "cap_one__broken.json"
    corrupt.write_text("{not json", encoding="utf-8")

    assert store.for_capture("cap_one") is not None
    assert len(store.iter_all()) == 1


def test_missing_capture_returns_none(tmp_path: Path) -> None:
    store = FileSystemItemNoteStore(tmp_path)

    assert store.for_capture("cap_absent") is None
    assert store.iter_all() == ()


def test_payload_has_schema_version(tmp_path: Path) -> None:
    store = FileSystemItemNoteStore(tmp_path)
    store.save(note("cap_one"))

    path = next((tmp_path / "item-notes").rglob("*.json"))
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert payload["schema_version"] == "item-note/v1"
    assert payload["capture_id"] == "cap_one"
