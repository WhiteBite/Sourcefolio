from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlsplit

from pydantic import JsonValue

from sourcefolio.application.extraction_ports import ExtractionRepository
from sourcefolio.application.item_note import ItemNote, ItemNoteStore, domain_topics
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.markdown import (
    escape,
    generated_callout,
    generated_frontmatter,
)
from sourcefolio.application.ports import ArtifactLocator, SourcePacketRepository
from sourcefolio.application.projection_ports import ProjectionStore
from sourcefolio.application.projection_types import GeneratedDocument
from sourcefolio.application.saved_index import (
    saved_comments,
    saved_index,
    saved_int,
    saved_str,
)
from sourcefolio.application.visual_note import VisualNoteStore
from sourcefolio.domain.source import ArtifactRef, SourcePacket
from sourcefolio.domain.visual import VisualNote

_MAX_COMMENTS = 10


def _card_title(packet: SourcePacket) -> str:
    if packet.title:
        return packet.title
    saved = saved_index(packet)
    description = saved_str(saved, "desc") or ""
    for line in description.splitlines():
        cleaned = " ".join(line.split())
        if cleaned and not cleaned.startswith("#"):
            return cleaned[:120]
    return f"{packet.source.kind.value} {packet.source.external_id or packet.source_id[:12]}"


def _link(url: str, label: str) -> str:
    if urlsplit(url).scheme not in {"http", "https", "file"}:
        return f"`{escape(url)}`"
    destination = url.replace(" ", "%20").replace("<", "%3C").replace(">", "%3E")
    return f"[{escape(label)}](<{destination}>)"


def _artifact_row(artifact: ArtifactRef, artifacts: ArtifactLocator) -> str:
    uri = artifacts.uri(artifact.artifact_id)
    return "| {role} | {media_type} | {size} | `{sha}` | {link} |".format(
        role=escape(artifact.role.value, table=True),
        media_type=escape(artifact.media_type, table=True),
        size=artifact.size_bytes,
        sha=artifact.sha256,
        link=_link(uri, "open"),
    )


def _comment_likes(comment: Mapping[str, JsonValue]) -> int:
    value = saved_int(comment, "likes")
    return value if value is not None else -1


def _top_comments(
    comments: tuple[Mapping[str, JsonValue], ...],
) -> list[Mapping[str, JsonValue]]:
    indexed = list(enumerate(comments))
    indexed.sort(key=lambda pair: (-_comment_likes(pair[1]), pair[0]))
    return [comment for _, comment in indexed[:_MAX_COMMENTS]]


class SourceCardProjection:
    NAMESPACE = "source-cards"

    def __init__(
        self,
        *,
        packets: SourcePacketRepository,
        artifacts: ArtifactLocator,
        store: ProjectionStore,
        extractions: ExtractionRepository | None = None,
        notes: ItemNoteStore | None = None,
        visual_notes: VisualNoteStore | None = None,
    ) -> None:
        self._packets = packets
        self._artifacts = artifacts
        self._store = store
        self._extractions = extractions
        self._notes = notes
        self._visual_notes = visual_notes

    def rebuild(self) -> int:
        latest = latest_capture_per_source(self._packets.iter_packets())
        packets = sorted(
            latest.values(),
            key=lambda packet: (-packet.captured_at.timestamp(), packet.capture_id),
        )
        documents = [self.render(packet) for packet in packets]
        self._store.replace_namespace(self.NAMESPACE, (*documents, self._index(packets)))
        return len(documents)

    def _index(self, packets: list[SourcePacket]) -> GeneratedDocument:
        described = [packet for packet in packets if self._note_for(packet) is not None]
        lines = [
            "---",
            generated_frontmatter(
                {
                    "title": "Источники",
                    "card_count": len(packets),
                    "described_count": len(described),
                },
                schema_version="source-card-index/v1",
                generator_version="1",
            ),
            "---",
            "",
            "# Источники",
            "",
            *generated_callout(
                "Rebuilt from immutable source packets. Human notes live outside this namespace."
            ),
            "",
            f"Описано: {len(described)} из {len(packets)}.",
            "",
            "| Дата | Автор | Что это | Теги | Карточка |",
            "|---|---|---|---|---|",
        ]
        for packet in packets:
            note = self._note_for(packet)
            saved = saved_index(packet)
            date = (saved_str(saved, "post_created_at") or packet.captured_at.date().isoformat())[
                :10
            ]
            author = saved_str(saved, "author") or "—"
            about = (note.summary if note is not None else "") or _card_title(packet)
            topics = ", ".join(domain_topics(note)) if note is not None else ""
            link = f"[[{packet.capture_id}|{escape(about[:60])}]]"
            lines.append(
                f"| {escape(date, table=True)} | {escape(author, table=True)} | "
                f"{escape(about[:120], table=True)} | {escape(topics, table=True)} | {link} |"
            )
        lines.append("")
        return GeneratedDocument(path="index.md", content="\n".join(lines))

    def _visual_for(self, packet: SourcePacket) -> tuple[VisualNote, ...]:
        if self._visual_notes is None:
            return ()
        return self._visual_notes.for_capture(packet.capture_id)

    def _note_for(self, packet: SourcePacket) -> ItemNote | None:
        if self._notes is None:
            return None
        return self._notes.for_capture(packet.capture_id)

    def render(self, packet: SourcePacket) -> GeneratedDocument:
        records = tuple(
            self._extractions.iter_for_capture(packet.capture_id)
            if self._extractions is not None
            else ()
        )
        note = self._notes.for_capture(packet.capture_id) if self._notes is not None else None
        visuals = self._visual_for(packet)
        collections = [collection.name for collection in packet.collections]
        saved = saved_index(packet)
        author = saved_str(saved, "author")
        video_type = saved_str(saved, "type")
        post_created_at = saved_str(saved, "post_created_at")
        description = saved_str(saved, "desc")
        comments = saved_comments(saved)
        title = packet.title or (
            f"{packet.source.kind.value} {packet.source.external_id or packet.source_id[:12]}"
        )
        frontmatter = generated_frontmatter(
            {
                "title": title,
                "source_id": packet.source_id,
                "capture_id": packet.capture_id,
                "platform": packet.source.platform,
                "kind": packet.source.kind.value,
                "external_id": packet.source.external_id,
                "canonical_url": packet.source.canonical_url,
                "captured_at": packet.captured_at.isoformat(),
                "status": packet.status.value,
                "collections": collections,
                "author": author,
                "video_type": video_type,
                "post_created_at": post_created_at,
                "artifact_count": len(packet.artifacts),
                "derived_extraction_count": len(records),
                "derived_extraction_kinds": sorted(
                    {record.request.kind.value for record in records}
                ),
                "has_derived_text": any(bool(record.text.strip()) for record in records),
                "item_kind": note.kind if note is not None else None,
                "item_confidence": note.confidence if note is not None else None,
                "item_topics": list(domain_topics(note)) if note is not None else None,
                "item_evidence": (note.evidence or None) if note is not None else None,
                "item_repositories": list(note.repositories) if note is not None else None,
                "has_visual_note": bool(visuals),
            },
            schema_version="source-card/v1",
            generator_version="3",
        )
        lines = [
            "---",
            frontmatter,
            "---",
            "",
            f"# {escape(title)}",
            "",
            *generated_callout(
                "Rebuildable from immutable source packets. "
                "Edit human notes outside this namespace."
            ),
            "",
            "## Source",
            "",
        ]
        if packet.source.canonical_url:
            lines.append(f"- URL: {_link(packet.source.canonical_url, 'open original')}")
        lines.extend(
            [
                f"- Source ID: `{packet.source_id}`",
                f"- Capture ID: `{packet.capture_id}`",
                f"- Captured: `{packet.captured_at.isoformat()}`",
                f"- Status: **{packet.status.value}**",
                f"- Collections: {escape(', '.join(collections)) if collections else '—'}",
            ]
        )
        if author is not None:
            lines.append(f"- Author: {escape(author)}")
        if video_type is not None:
            lines.append(f"- Type: {escape(video_type)}")
        if post_created_at is not None:
            lines.append(f"- Posted: `{escape(post_created_at)}`")
        lines.append("")
        if description is not None:
            lines.extend(["## Description", "", escape(description), ""])
        if note is not None:
            lines.extend(["## Summary", "", escape(note.summary), ""])
            if note.value:
                lines.extend(["## Value", "", escape(note.value), ""])
            if note.evidence:
                lines.extend([f"> {escape(note.evidence)}", ""])
            if note.topics:
                topics = ", ".join(f"`{topic}`" for topic in note.topics)
                lines.extend(["## Topics", "", topics, ""])
            lines.extend(
                [
                    f"- Note kind: **{note.kind}** · confidence: **{note.confidence}**",
                    f"- Note model: `{escape(note.model)}`",
                    "",
                ]
            )
            if note.repositories:
                lines.extend(["## Repositories", ""])
                lines.extend(f"- {_link(url, url)}" for url in note.repositories)
                lines.append("")
            if note.limitations:
                lines.extend([f"- Note limitations: {escape('; '.join(note.limitations))}", ""])
        if comments:
            lines.extend(
                [
                    "## Comments",
                    "",
                    "| Author | Likes | Date | Text |",
                    "|---|---:|---|---|",
                ]
            )
            for comment in _top_comments(comments):
                likes = saved_int(comment, "likes")
                lines.append(
                    "| {author} | {likes} | {date} | {text} |".format(
                        author=escape(saved_str(comment, "author") or "—", table=True),
                        likes=likes if likes is not None else "—",
                        date=escape(saved_str(comment, "created_at") or "—", table=True),
                        text=escape(saved_str(comment, "text") or "—", table=True),
                    )
                )
            lines.append("")
        if packet.limitations:
            lines.extend(["## Limitations", ""])
            lines.extend(f"- {escape(item)}" for item in packet.limitations)
            lines.append("")

        if visuals:
            lines.extend(["## Design", ""])
            for visual in visuals:
                anchor = (
                    f"slide {visual.slide}"
                    if visual.slide is not None
                    else f"{visual.frame_seconds:.1f}s"
                )
                lines.extend([f"### {anchor}", ""])
                lines.extend([escape(visual.summary), ""])
                if visual.layout:
                    lines.append(f"- Layout: {escape(visual.layout)}")
                if visual.components:
                    lines.append(f"- Components: {escape(', '.join(visual.components))}")
                if visual.palette:
                    lines.append(f"- Palette: {escape(', '.join(visual.palette))}")
                if visual.typography:
                    lines.append(f"- Typography: {escape(visual.typography)}")
                if visual.reusable:
                    lines.append(f"- Reusable: {escape('; '.join(visual.reusable))}")
                lines.append("")
                if visual.text_quotes:
                    lines.extend("> " + escape(quote) for quote in visual.text_quotes)
                    lines.append("")
                if visual.limitations:
                    lines.extend(f"- Limitation: {escape(item)}" for item in visual.limitations)
                    lines.append("")

        lines.extend(
            [
                "## Artifacts",
                "",
                "| Role | Media type | Bytes | SHA-256 | Link |",
                "|---|---|---:|---|---|",
            ]
        )
        lines.extend(_artifact_row(artifact, self._artifacts) for artifact in packet.artifacts)
        lines.extend(["", "## Derived text", ""])
        if not records:
            lines.append("No OCR or ASR records are available for this capture.")
        for record in records:
            request = record.request
            heading = f"{escape(request.kind.value)} · `{escape(request.locator.canonical)}`"
            extractor = (
                f"{escape(request.extractor.actor_id)} / "
                f"{escape(request.extractor.version or 'unknown')}"
            )
            artifact_link = _link(
                self._artifacts.uri(request.artifact_id),
                "open artifact",
            )
            lines.extend(
                [
                    f"### {heading}",
                    "",
                    f"- Extraction ID: `{record.extraction_id}`",
                    f"- Request ID: `{record.request_id}`",
                    f"- Created: `{record.created_at.isoformat()}`",
                    f"- Extractor: `{extractor}`",
                    f"- Artifact: {artifact_link}",
                    f"- Excerpt: {escape(record.excerpt) if record.excerpt else '—'}",
                ]
            )
            if record.limitations:
                lines.append(f"- Limitations: {escape('; '.join(record.limitations))}")
            lines.append("")
        lines.extend(
            [
                "",
                "## Collector provenance",
                "",
                f"- Actor: `{packet.collector.actor_kind.value}:{packet.collector.actor_id}`",
                f"- Method: `{escape(packet.collector.method)}`",
                f"- Version: `{escape(packet.collector.version or 'unknown')}`",
                "",
            ]
        )
        return GeneratedDocument(
            path=f"{packet.source_id}/{packet.capture_id}.md",
            content="\n".join(lines),
        )
