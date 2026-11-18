from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest
from pydantic import JsonValue

from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemSourcePacketRepository,
)
from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.application.item_note import (
    ItemNote,
    ItemNoteQuery,
    ItemNoteRunner,
    build_item_prompt,
    domain_topics,
    extract_links,
)
from sourcefolio.domain.common import ActorKind, Provenance
from sourcefolio.domain.source import (
    ArtifactRole,
    CaptureId,
    CollectionMembership,
    SourceIdentity,
    SourceKind,
)

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)

GOOD = {
    "summary": "Видео про харнесс агентов на компьютере.",
    "value": "Показан MCP-сервер для оркестрации агентов.",
    "topics": ["mcp", "agents", "#Agents", "mcp", "@@@", "llm"],
    "kind": "tool",
    "confidence": "high",
    "evidence": "MCP-сервер",
}


class FakeChatClient:
    def __init__(self, payload: dict[str, object] | None = None, *, raw: str | None = None) -> None:
        self.payload = payload if payload is not None else GOOD
        self.raw = raw
        self.calls: list[tuple[str, str]] = []

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        self.calls.append((system_prompt, user_prompt))
        if self.raw is not None:
            return self.raw
        return json.dumps(self.payload, ensure_ascii=False)


class FakeCache:
    def __init__(self) -> None:
        self.entries: dict[str, Mapping[str, JsonValue]] = {}

    def load(self, key: str) -> Mapping[str, JsonValue] | None:
        return self.entries.get(key)

    def save(self, key: str, payload: Mapping[str, JsonValue]) -> None:
        self.entries[key] = payload


class FakeNoteStore:
    def __init__(self) -> None:
        self.saved: list[ItemNote] = []

    def save(self, note: ItemNote) -> None:
        self.saved.append(note)

    def for_capture(self, capture_id: CaptureId) -> ItemNote | None:
        for note in reversed(self.saved):
            if note.capture_id == capture_id:
                return note
        return None

    def iter_all(self) -> tuple[ItemNote, ...]:
        return tuple(self.saved)


def add_packet(
    root: Path,
    external_id: str,
    *,
    collection: str = "нейронки",
    desc: str = "MCP-сервер для агентов",
) -> str:
    packet = (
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
                collections=(CollectionMembership(name=collection),),
                artifacts=(
                    ArtifactPayload(
                        role=ArtifactRole.CAPTION_TEXT,
                        media_type="text/plain",
                        stream=BytesIO(b"caption"),
                    ),
                ),
                metadata={
                    "saved_index": {
                        "type": "video",
                        "author": "author",
                        "desc": desc,
                        "comments": [],
                    }
                },
            )
        )
        .packet
    )
    return packet.capture_id


def runner(
    root: Path,
    client: FakeChatClient,
    *,
    cache: FakeCache | None = None,
    notes: FakeNoteStore | None = None,
) -> tuple[ItemNoteRunner, FakeCache, FakeNoteStore]:
    cache = cache or FakeCache()
    notes = notes or FakeNoteStore()
    return (
        ItemNoteRunner(
            packets=FileSystemSourcePacketRepository(root),
            client=client,
            cache=cache,
            notes=notes,
            model="test-model",
            clock=lambda: NOW,
        ),
        cache,
        notes,
    )


def test_item_note_describes_and_tags_item(tmp_path: Path) -> None:
    capture_id = add_packet(tmp_path, "one", desc="MCP-сервер для агентов")
    client = FakeChatClient()
    item_runner, cache, notes = runner(tmp_path, client)

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",)))

    assert report.items_scanned == 1
    assert report.processed == 1
    assert report.failed == 0
    assert len(cache.entries) == 1
    note = notes.saved[0]
    assert note.capture_id == capture_id
    assert note.summary.startswith("Видео про харнесс")
    assert note.topics == ("mcp", "agents", "llm")
    assert note.kind == "tool"
    assert note.confidence == "high"
    assert note.evidence == "MCP-сервер"
    assert note.needs_media is True
    assert note.limitations == ("metadata only: video and audio were not transcribed",)
    assert "MCP-сервер для агентов" in client.calls[0][1]


def test_item_note_reuses_cache(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    client = FakeChatClient()
    item_runner, cache, notes = runner(tmp_path, client)

    first = item_runner.run(ItemNoteQuery(collections=("нейронки",)))
    second = item_runner.run(ItemNoteQuery(collections=("нейронки",)))

    assert first.processed == 1
    assert second.skipped_cached == 1
    assert second.processed == 0
    assert len(client.calls) == 1
    assert len(cache.entries) == 1
    assert len(notes.saved) == 2


def test_item_note_refresh_bypasses_cache(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    client = FakeChatClient()
    item_runner, _, _ = runner(tmp_path, client)

    item_runner.run(ItemNoteQuery(collections=("нейронки",)))
    report = item_runner.run(ItemNoteQuery(collections=("нейронки",), refresh=True))

    assert report.processed == 1
    assert len(client.calls) == 2


def test_item_note_fails_honestly_without_json(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    item_runner, cache, notes = runner(tmp_path, FakeChatClient(raw="no json here"))

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",)))

    assert report.failed == 1
    assert report.processed == 0
    assert cache.entries == {}
    assert notes.saved == []
    assert report.results[0].error is not None


def test_item_note_rejects_unknown_kind(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    payload = dict(GOOD)
    payload["kind"] = "banana"
    item_runner, _, notes = runner(tmp_path, FakeChatClient(payload))

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",)))

    assert report.failed == 1
    assert notes.saved == []
    assert "kind" in (report.results[0].error or "")


def test_item_note_rejects_missing_summary(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    payload = dict(GOOD)
    payload["summary"] = "   "
    item_runner, _, notes = runner(tmp_path, FakeChatClient(payload))

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",)))

    assert report.failed == 1
    assert notes.saved == []


def test_item_note_drops_evidence_missing_from_source(tmp_path: Path) -> None:
    add_packet(tmp_path, "one", desc="совсем другой текст")
    payload = dict(GOOD)
    payload["evidence"] = "этой цитаты нет в источнике"
    item_runner, _, notes = runner(tmp_path, FakeChatClient(payload))

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",)))

    assert report.processed == 1
    note = notes.saved[0]
    assert note.evidence == ""
    assert "evidence quote not found in source text" in note.limitations


def test_item_note_dry_run_writes_nothing(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    client = FakeChatClient()
    item_runner, cache, notes = runner(tmp_path, client)

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",), dry_run=True))

    assert report.dry_run is True
    assert report.items_scanned == 1
    assert len(report.previews) == 1
    assert client.calls == []
    assert cache.entries == {}
    assert notes.saved == []


def test_item_note_filters_by_collection(tmp_path: Path) -> None:
    add_packet(tmp_path, "one", collection="нейронки")
    add_packet(tmp_path, "two", collection="фильмы")
    item_runner, _, notes = runner(tmp_path, FakeChatClient())

    report = item_runner.run(ItemNoteQuery(collections=("Нейронки",)))

    assert report.items_scanned == 1
    assert len(notes.saved) == 1


def test_item_note_respects_limit(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    add_packet(tmp_path, "two")
    item_runner, _, notes = runner(tmp_path, FakeChatClient())

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",), limit=1))

    assert report.items_scanned == 1
    assert len(notes.saved) == 1


def test_item_note_prefers_pre_ranked_items(tmp_path: Path) -> None:
    add_packet(tmp_path, "plain", desc="#promo #hashtags")
    add_packet(
        tmp_path, "rich", desc="https://github.com/owner/repo agent harness, pip install mcp-server"
    )
    client = FakeChatClient()
    item_runner, _, _ = runner(tmp_path, client)

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",), limit=1))

    assert report.items_scanned == 1
    assert "https://github.com/owner/repo" in client.calls[0][1]
    assert "#promo" not in client.calls[0][1]


def test_item_note_runs_concurrently_and_keeps_order(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    add_packet(tmp_path, "two")
    add_packet(tmp_path, "three")
    client = FakeChatClient()
    item_runner, _, notes = runner(tmp_path, client)

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",), concurrency=3))

    assert report.items_scanned == 3
    assert report.processed == 3
    assert len(client.calls) == 3
    assert len(notes.saved) == 3
    capture_ids = [item.capture_id for item in report.results]
    assert capture_ids == [note.capture_id for note in notes.saved]
    assert capture_ids == sorted(capture_ids, key=lambda value: capture_ids.index(value))


class FlakyChatClient(FakeChatClient):
    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        if self.failures > 0:
            self.failures -= 1
            self.calls.append((system_prompt, user_prompt))
            raise RuntimeError("LLM request failed with status 429")
        return super().complete(system_prompt, user_prompt)


def test_item_note_retries_transient_failures(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    client = FlakyChatClient(failures=2)
    cache = FakeCache()
    notes = FakeNoteStore()
    item_runner = ItemNoteRunner(
        packets=FileSystemSourcePacketRepository(tmp_path),
        client=client,
        cache=cache,
        notes=notes,
        model="test-model",
        clock=lambda: NOW,
        sleep=lambda _: None,
    )

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",)))

    assert report.processed == 1
    assert report.failed == 0
    assert len(client.calls) == 3
    assert len(notes.saved) == 1


def test_item_note_query_rejects_zero_concurrency() -> None:
    with pytest.raises(ValueError, match="concurrency"):
        ItemNoteQuery(concurrency=0)


def test_item_note_parses_structured_lists() -> None:
    payload = dict(GOOD)
    payload["entities"] = ["agent-desktop", "Claude Code", 42, "agent-desktop"]
    payload["mechanics"] = ["reads the accessibility tree", ""]
    payload["facts"] = ["273 tokens instead of 4000"]

    note = ItemNote.from_text(
        json.dumps(payload, ensure_ascii=False),
        source_id="src_one",
        capture_id="cap_one",
        model="test-model",
        prompt_fingerprint="fp",
        evidence_material="agent-desktop 273 tokens instead of 4000",
        clock=lambda: NOW,
    )

    assert note.entities == ("agent-desktop", "Claude Code")
    assert note.mechanics == ("reads the accessibility tree",)
    assert note.facts == ("273 tokens instead of 4000",)


def test_extract_links_dedupes_and_flags_repositories() -> None:
    text = (
        "Смотри https://github.com/vercel-labs/agent-desktop и "
        "https://example.com/tool and https://github.com/vercel-labs/agent-desktop."
    )

    links = extract_links(text)

    assert links == (
        "https://github.com/vercel-labs/agent-desktop",
        "https://example.com/tool",
    )
    assert ItemNote.from_text(
        json.dumps(GOOD),
        source_id="src_one",
        capture_id="cap_one",
        model="test-model",
        prompt_fingerprint="fp",
        evidence_material=text,
        clock=lambda: NOW,
    ).repositories == ("https://github.com/vercel-labs/agent-desktop",)


def test_item_note_resolves_bare_repository_references() -> None:
    note = ItemNote.from_text(
        json.dumps(GOOD),
        source_id="src_one",
        capture_id="cap_one",
        model="test-model",
        prompt_fingerprint="fp",
        evidence_material="repo: github.com/vercel-labs/agent-desktop and https://example.com/x",
        self_url="https://www.tiktok.com/@x/video/1",
        clock=lambda: NOW,
    )

    assert note.repositories == ("https://github.com/vercel-labs/agent-desktop",)
    assert note.links == ("https://example.com/x",)


def test_item_note_drops_model_links_absent_from_source() -> None:
    payload = dict(GOOD)
    payload["links"] = ["https://github.com/invented/repo"]

    note = ItemNote.from_text(
        json.dumps(payload, ensure_ascii=False),
        source_id="src_one",
        capture_id="cap_one",
        model="test-model",
        prompt_fingerprint="fp",
        evidence_material="текст без ссылок",
        clock=lambda: NOW,
    )

    assert note.links == ()
    assert note.repositories == ()


def test_item_note_counts_low_confidence(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    payload = dict(GOOD)
    payload["confidence"] = "low"
    payload["topics"] = ["promo"]
    item_runner, _, _ = runner(tmp_path, FakeChatClient(payload))

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",)))

    assert report.low_confidence == 1


def test_build_item_prompt_includes_ocr_text(tmp_path: Path) -> None:
    add_packet(tmp_path, "one", desc="описание")
    packet = next(FileSystemSourcePacketRepository(tmp_path).iter_packets())

    prompt = build_item_prompt(packet, "OCR строка")

    assert "Description: описание" in prompt
    assert "OCR text:" in prompt
    assert "OCR строка" in prompt


def test_domain_topics_strips_entity_names() -> None:
    note = ItemNote(
        source_id="src_one",
        capture_id="cap_one",
        model="test-model",
        prompt_fingerprint="fp",
        created_at=NOW,
        summary="s",
        value="",
        topics=("agents", "agent-desktop", "vercel", "llm"),
        entities=("agent-desktop", "Vercel Labs", "Claude Code"),
        kind="tool",
        confidence="high",
    )

    assert domain_topics(note) == ("agents", "llm")


def test_item_note_batches_several_items_in_one_call(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    add_packet(tmp_path, "two")
    source_ids = [
        packet.source_id for packet in FileSystemSourcePacketRepository(tmp_path).iter_packets()
    ]
    client = FakeChatClient(raw=json.dumps([dict(GOOD, id=sid) for sid in source_ids]))
    item_runner, cache, notes = runner(tmp_path, client)

    report = item_runner.run(ItemNoteQuery(batch_size=2))

    assert len(client.calls) == 1
    assert report.processed == 2
    assert len(notes.saved) == 2
    assert len(cache.entries) == 2

    again = item_runner.run(ItemNoteQuery(batch_size=2))
    assert again.skipped_cached == 2
    assert len(client.calls) == 1

    single = item_runner.run(ItemNoteQuery(batch_size=1, limit=1))
    assert len(client.calls) == 2
    assert single.processed == 1


def test_item_note_batch_falls_back_when_object_is_missing(tmp_path: Path) -> None:
    add_packet(tmp_path, "one")
    add_packet(tmp_path, "two")
    source_ids = [
        packet.source_id for packet in FileSystemSourcePacketRepository(tmp_path).iter_packets()
    ]

    class SequenceClient:
        def __init__(self) -> None:
            self.responses = [
                json.dumps([dict(GOOD, id=source_ids[0])]),
                json.dumps(GOOD),
            ]
            self.calls: list[tuple[str, str]] = []

        def complete(self, system_prompt: str, user_prompt: str) -> str:
            self.calls.append((system_prompt, user_prompt))
            return self.responses[min(len(self.calls) - 1, len(self.responses) - 1)]

    client = SequenceClient()
    item_runner, _cache, notes = runner(tmp_path, client)

    report = item_runner.run(ItemNoteQuery(batch_size=2))

    assert len(client.calls) == 2
    assert report.processed == 2
    assert len(notes.saved) == 2


class FakeVisualStore:
    def __init__(self, note) -> None:
        self._note = note

    def save(self, note) -> None:
        raise AssertionError("notes must not be rewritten here")

    def for_frame(self, capture_id, frame_seconds):
        return None

    def for_capture(self, capture_id):
        return (self._note,) if capture_id == self._note.capture_id else ()

    def iter_all(self):
        return (self._note,)


def visual_fixture(capture_id):
    from sourcefolio.domain.visual import VisualNote

    return VisualNote.create(
        source_id="src_" + "0" * 64,
        capture_id=capture_id,
        artifact_id="art_" + "0" * 64,
        frame_seconds=0.0,
        model="fake-vision",
        prompt_fingerprint="fp",
        created_at=NOW,
        summary="Две колонки и карточки",
        layout="Узкий сайдбар слева",
        components=["sidebar", "card"],
        typography="sans-serif",
        reusable=["иконки в узком сайдбаре"],
    )


def test_item_note_prompt_includes_the_visual_reading(tmp_path: Path) -> None:
    capture_id = add_packet(tmp_path, "one")
    client = FakeChatClient()
    item_runner = ItemNoteRunner(
        packets=FileSystemSourcePacketRepository(tmp_path),
        client=client,
        cache=FakeCache(),
        notes=FakeNoteStore(),
        model="test-model",
        clock=lambda: NOW,
        visual_notes=FakeVisualStore(visual_fixture(capture_id)),
    )

    report = item_runner.run(ItemNoteQuery(collections=("нейронки",)))

    assert report.processed == 1
    prompt = client.calls[0][1]
    assert "Visual reading of the frames" in prompt
    assert "Узкий сайдбар слева" in prompt
    assert "иконки в узком сайдбаре" in prompt
