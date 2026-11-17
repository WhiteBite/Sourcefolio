from __future__ import annotations

from collections import defaultdict

from sourcefolio.application.item_note import (
    ItemNote,
    ItemNoteStore,
    domain_topics,
    normalize_topic,
)
from sourcefolio.application.markdown import (
    card_link_ids,
    escape,
    generated_callout,
    generated_frontmatter,
)
from sourcefolio.application.projection_ports import ProjectionStore
from sourcefolio.application.projection_types import GeneratedDocument

_MAX_ENTRIES_PER_TAG = 200


class TagIndexProjection:
    NAMESPACE = "tags"

    def __init__(
        self,
        *,
        store: ProjectionStore,
        notes: ItemNoteStore,
        generated_prefix: str = "_generated/sourcefolio",
    ) -> None:
        self._store = store
        self._notes = notes
        self._prefix = generated_prefix.strip("/")

    def rebuild(self) -> int:
        notes = self._notes.iter_all()
        by_topic: dict[str, list[ItemNote]] = defaultdict(list)
        for note in notes:
            for topic in sorted({normalize_topic(item) for item in domain_topics(note)}):
                by_topic[topic].append(note)
        documents = [self._index(by_topic, total=len(notes))]
        documents.extend(
            self._tag_page(topic, entries) for topic, entries in sorted(by_topic.items())
        )
        return self._store.replace_namespace(self.NAMESPACE, documents)

    def _index(self, by_topic: dict[str, list[ItemNote]], *, total: int) -> GeneratedDocument:
        lines = [
            "---",
            generated_frontmatter(
                {
                    "title": "Tags",
                    "tag_count": len(by_topic),
                    "item_count": total,
                },
                schema_version="tag-index/v1",
                generator_version="1",
            ),
            "---",
            "",
            "# Tags",
            "",
            *generated_callout(
                "Rebuilt from item notes (agent inference), not from creator claims. "
                "Edit human notes outside this namespace."
            ),
            "",
        ]
        if not by_topic:
            lines.extend(["No item notes yet: run `sourcefolio item-note` first.", ""])
        else:
            lines.extend(["| Tag | Items |", "|---|---:|"])
            for topic in sorted(by_topic):
                target = f"{self._prefix}/{self.NAMESPACE}/{topic}"
                lines.append(f"| [[{target}\\|{topic}]] | {len(by_topic[topic])} |")
            lines.append("")
        return GeneratedDocument(path="index.md", content="\n".join(lines))

    def _tag_page(self, topic: str, entries: list[ItemNote]) -> GeneratedDocument:
        ordered = sorted(entries, key=lambda note: note.source_id)
        lines = [
            "---",
            generated_frontmatter(
                {
                    "title": topic,
                    "tag": topic,
                    "item_count": len(ordered),
                },
                schema_version="tag-page/v1",
                generator_version="1",
            ),
            "---",
            "",
            f"# {escape(topic)}",
            "",
            f"{len(ordered)} item(s).",
            "",
        ]
        for note in ordered[:_MAX_ENTRIES_PER_TAG]:
            alias = escape(note.summary[:60] or note.source_id[:12])
            lines.append(f"- {card_link_ids(self._prefix, note.source_id, note.capture_id, alias)}")
        if len(ordered) > _MAX_ENTRIES_PER_TAG:
            lines.extend(
                [
                    "",
                    f"Showing {_MAX_ENTRIES_PER_TAG} of {len(ordered)} items.",
                ]
            )
        lines.append("")
        return GeneratedDocument(path=f"{topic}.md", content="\n".join(lines))
