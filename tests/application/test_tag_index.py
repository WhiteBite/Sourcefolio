from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import yaml

from sourcefolio.adapters.filesystem.projections import FileSystemProjectionStore
from sourcefolio.application.item_note import ItemNote, normalize_topic
from sourcefolio.application.tag_index import TagIndexProjection

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


class FakeNoteStore:
    def __init__(self, notes: tuple[ItemNote, ...]) -> None:
        self._notes = notes

    def save(self, note: ItemNote) -> None:
        raise AssertionError("tag index must not write notes")

    def for_capture(self, capture_id: str) -> ItemNote | None:
        return None

    def iter_all(self) -> tuple[ItemNote, ...]:
        return self._notes


def note(source_id: str, capture_id: str, summary: str, topics: tuple[str, ...]) -> ItemNote:
    return ItemNote(
        source_id=source_id,
        capture_id=capture_id,
        model="test-model",
        prompt_fingerprint="abc123",
        created_at=NOW,
        summary=summary,
        value="",
        topics=topics,
        kind="tool",
        confidence="high",
    )


def projection(tmp_path: Path, notes: tuple[ItemNote, ...]) -> tuple[TagIndexProjection, Path]:
    generated = tmp_path / "_generated" / "sourcefolio"
    store = FileSystemProjectionStore(generated)
    return (
        TagIndexProjection(
            store=store,
            notes=FakeNoteStore(notes),
            generated_prefix="_generated/sourcefolio",
        ),
        generated / "tags",
    )


def test_tag_index_lists_topics_and_pages(tmp_path: Path) -> None:
    index, root = projection(
        tmp_path,
        (
            note("src_a", "cap_a", "Про MCP-серверы", ("mcp", "agents")),
            note("src_b", "cap_b", "Ещё про агентов", ("agents",)),
        ),
    )

    count = index.rebuild()

    assert count == 3
    index_content = (root / "index.md").read_text(encoding="utf-8")
    properties = yaml.safe_load(index_content.split("---", 2)[1])
    assert properties["tag_count"] == 2
    assert properties["item_count"] == 2
    assert "| [[_generated/sourcefolio/tags/agents\\|agents]] | 2 |" in index_content
    agents = (root / "agents.md").read_text(encoding="utf-8")
    assert "2 item(s)." in agents
    assert "cap_a" in agents
    assert "cap_b" in agents
    mcp = (root / "mcp.md").read_text(encoding="utf-8")
    assert "1 item(s)." in mcp


def test_tag_index_merges_aliases(tmp_path: Path) -> None:
    index, root = projection(
        tmp_path,
        (
            note("src_a", "cap_a", "first", ("ai-agents", "llm")),
            note("src_b", "cap_b", "second", ("agent", "llms")),
        ),
    )

    index.rebuild()

    agents = (root / "agents.md").read_text(encoding="utf-8")
    llm = (root / "llm.md").read_text(encoding="utf-8")
    assert "2 item(s)." in agents
    assert "2 item(s)." in llm
    assert not (root / "ai-agents.md").exists()
    assert not (root / "llms.md").exists()


def test_normalize_topic_folds_separators_and_aliases() -> None:
    assert normalize_topic("AI Agents") == "agents"
    assert normalize_topic("#Model Context Protocol") == "mcp"
    assert normalize_topic("text_to_speech") == "tts"
    assert normalize_topic("  LLMs  ") == "llm"
    assert normalize_topic("Custom Tag") == "custom-tag"


def test_tag_index_without_notes_hint(tmp_path: Path) -> None:
    index, root = projection(tmp_path, ())

    assert index.rebuild() == 1
    content = (root / "index.md").read_text(encoding="utf-8")
    assert "sourcefolio item-note" in content


def test_tag_index_rebuild_removes_stale_pages(tmp_path: Path) -> None:
    index, root = projection(tmp_path, (note("src_a", "cap_a", "s", ("old-tag",)),))
    index.rebuild()
    assert (root / "old-tag.md").is_file()

    refreshed, root_again = projection(tmp_path, (note("src_a", "cap_a", "s", ("new-tag",)),))
    refreshed.rebuild()

    assert root_again == root
    assert not (root / "old-tag.md").exists()
    assert (root / "new-tag.md").is_file()
