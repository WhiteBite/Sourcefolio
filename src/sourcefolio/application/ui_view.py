from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime

from pydantic import JsonValue

from sourcefolio.application.entity_extraction import find_hashtags
from sourcefolio.application.extraction_ports import ExtractionRepository
from sourcefolio.application.frontmatter import note_body, parse_frontmatter
from sourcefolio.application.item_note import ItemNote, ItemNoteStore, domain_topics
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.ports import ArtifactLocator, SourcePacketRepository
from sourcefolio.application.projection_ports import HumanNoteReader, ProjectionStore
from sourcefolio.application.projection_types import GeneratedDocument
from sourcefolio.application.registry_queue import RegistryQueue, RegistryQueueBuilder
from sourcefolio.application.saved_index import saved_index, saved_int, saved_str
from sourcefolio.application.visual_note import VisualNoteStore
from sourcefolio.domain.extraction import ExtractionRecord
from sourcefolio.domain.source import ArtifactRef, CaptureStatus, SourcePacket
from sourcefolio.domain.visual import VisualNote

_SCHEMA_VERSION = "sourcefolio-ui/v1"
_GENERATOR_VERSION = "5"
_MAX_TITLE_CHARS = 80
_NOTE_PREVIEW_CHARS = 120
_MAX_EXCERPTS = 3
_EXCERPT_CHARS = 200
_MEDIA_NOT_REQUESTED = "media capture was not requested"
_NOTE_HEADING = "## Заметки"
_HASHTAG_TOKEN = re.compile(r"(?<!\w)#\w+", re.UNICODE)

_EMPTY_ANNOTATION: dict[str, str | None] = {
    "my_title": None,
    "why_saved": None,
    "status": None,
    "note_preview": None,
}


def _artifact_view(
    artifact: ArtifactRef, artifacts: ArtifactLocator, uri_prefix: str = ""
) -> dict[str, object]:
    media_type = artifact.media_type
    uri = (
        f"{uri_prefix}{artifact.artifact_id}" if uri_prefix else artifacts.uri(artifact.artifact_id)
    )
    return {
        "artifact_id": artifact.artifact_id,
        "role": artifact.role.value,
        "media_type": media_type,
        "size_bytes": artifact.size_bytes,
        "sha256": artifact.sha256,
        "uri": uri,
        "is_image": media_type.startswith("image/"),
        "is_video": media_type.startswith("video/"),
    }


def _derived_view(records: tuple[ExtractionRecord, ...]) -> dict[str, object]:
    excerpts: list[dict[str, object]] = []
    kinds: set[str] = set()
    has_text = False
    for record in records:
        kind = record.request.kind.value
        kinds.add(kind)
        if record.text.strip():
            has_text = True
        if len(excerpts) >= _MAX_EXCERPTS:
            continue
        text = " ".join(record.excerpt.split())[:_EXCERPT_CHARS]
        excerpts.append(
            {
                "kind": kind,
                "locator": record.request.locator.canonical,
                "extractor": (
                    f"{record.request.extractor.actor_id}/"
                    f"{record.request.extractor.version or 'unknown'}"
                ),
                "text": text,
                "truncated": len(excerpts) == _MAX_EXCERPTS and len(records) > _MAX_EXCERPTS,
            }
        )
    return {
        "count": len(records),
        "kinds": sorted(kinds),
        "has_text": has_text,
        "excerpts": excerpts,
    }


def _clip_title(text: str) -> str:
    if len(text) <= _MAX_TITLE_CHARS:
        return text
    clipped = text[:_MAX_TITLE_CHARS]
    head = clipped.rsplit(" ", 1)[0]
    return f"{head}…" if head else f"{clipped.rstrip()}…"


def _is_hashtag_only(text: str) -> bool:
    return not _HASHTAG_TOKEN.sub("", text).strip()


def _display_title(
    my_title: str | None,
    packet_title: str | None,
    description: str | None,
    author: str | None,
    packet: SourcePacket,
) -> str:
    if my_title:
        return my_title
    if packet_title:
        return _clip_title(packet_title)
    if description:
        for line in description.splitlines():
            stripped = line.strip()
            if stripped and not _is_hashtag_only(stripped):
                return _clip_title(stripped)
    if author:
        return f"@{author}"
    return f"{packet.source.kind.value} {packet.source.external_id or packet.source_id[:12]}"


def display_title_for(packet: SourcePacket, my_title: str | None) -> str:
    saved = saved_index(packet)
    return _display_title(
        my_title,
        packet.title,
        saved_str(saved, "desc"),
        saved_str(saved, "author"),
        packet,
    )


def _snippet_for(title: str, description: str | None) -> str | None:
    if description is None or not description.strip():
        return None
    lines = description.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped == title or _clip_title(stripped) == title:
            rest = "\n".join(lines[index + 1 :]).strip()
            return rest or None
        break
    return description


def _marker(collections: list[str], author: str | None, kind: str) -> str:
    if collections:
        return collections[0][:1].upper()
    if author:
        return author[:1].upper()
    return kind[:1].upper()


def _hashtags_for(description: str | None) -> list[str]:
    if not description:
        return []
    return list(find_hashtags(description))


def _annotation_view(properties: Mapping[str, object], body: str) -> dict[str, str | None]:
    def prop(key: str) -> str | None:
        value = properties.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    stripped = body.strip()
    if stripped.startswith(_NOTE_HEADING):
        stripped = stripped[len(_NOTE_HEADING) :].strip()
    preview: str | None = stripped if stripped else None
    if preview is not None and len(preview) > _NOTE_PREVIEW_CHARS:
        preview = preview[:_NOTE_PREVIEW_CHARS] + "…"
    return {
        "my_title": prop("my_title"),
        "why_saved": prop("why_saved"),
        "status": prop("status"),
        "note_preview": preview,
    }


def _stats_view(saved: Mapping[str, JsonValue]) -> dict[str, int]:
    value = saved.get("stats")
    if not isinstance(value, dict):
        return {}
    stats: dict[str, int] = {}
    for key in ("plays", "likes", "comments", "shares"):
        number = saved_int(value, key)
        if number is not None:
            stats[key] = number
    return stats


def _media_state(packet: SourcePacket) -> str:
    if packet.status is CaptureStatus.COMPLETE:
        return "complete"
    if any(_MEDIA_NOT_REQUESTED in limitation for limitation in packet.limitations):
        return "metadata_only"
    return "partial"


def registry_view(queue: RegistryQueue) -> dict[str, object]:
    return {
        "snapshot_id": queue.snapshot_id,
        "generated_at": queue.generated_at,
        "hidden_by_fit": queue.hidden_by_fit,
        "projects": [
            {
                "project_id": project.project_id,
                "name": project.name,
                "candidates": [
                    {
                        "candidate_id": candidate.candidate_id,
                        "title": candidate.title,
                        "kind": candidate.kind.value,
                        "key": candidate.key,
                        "fit": candidate.fit.value,
                        "mention_count": candidate.mention_count,
                        "source_count": candidate.source_count,
                        "score": candidate.score,
                        "status": candidate.status,
                        "outcome": candidate.outcome,
                        "outcome_at": candidate.outcome_at,
                        "stale": candidate.stale,
                        "reason": candidate.reason,
                        "mentions": [
                            {
                                "source_id": mention.source_id,
                                "capture_id": mention.capture_id,
                                "url": mention.url,
                                "title": mention.title,
                                "quote": mention.quote,
                                "field": mention.field,
                                "fit": mention.fit.value,
                            }
                            for mention in candidate.mentions
                        ],
                    }
                    for candidate in project.candidates
                ],
            }
            for project in queue.projects
        ],
    }


class UiViewProjection:
    NAMESPACE = "ui"

    def __init__(
        self,
        *,
        packets: SourcePacketRepository,
        artifacts: ArtifactLocator,
        store: ProjectionStore,
        extractions: ExtractionRepository | None = None,
        notes: HumanNoteReader | None = None,
        item_notes: ItemNoteStore | None = None,
        limit: int | None = None,
        clock: Callable[[], datetime] | None = None,
        uri_prefix: str = "",
        registry: RegistryQueueBuilder | None = None,
        visual_notes: VisualNoteStore | None = None,
    ) -> None:
        if limit is not None and limit < 1:
            raise ValueError("limit must be at least 1")
        self._packets = packets
        self._artifacts = artifacts
        self._store = store
        self._extractions = extractions
        self._notes = notes
        self._item_notes = item_notes
        self._limit = limit
        self._clock = clock or (lambda: datetime.now(UTC))
        self._uri_prefix = uri_prefix
        self._registry = registry
        self._visual_notes = visual_notes

    def rebuild(self) -> int:
        payload = self._build_payload()
        self._store.replace_namespace(self.NAMESPACE, [self._render_document(payload)])
        items = payload["items"]
        return len(items) if isinstance(items, list) else 0

    def render(self, packets: Iterable[SourcePacket] | None = None) -> GeneratedDocument:
        return self._render_document(self._build_payload(packets))

    def _render_document(self, payload: dict[str, object]) -> GeneratedDocument:
        return GeneratedDocument(path="index.html", content=_render_html(payload))

    def _build_annotations(self) -> dict[str, dict[str, str | None]]:
        if self._notes is None:
            return {}
        annotations: dict[str, dict[str, str | None]] = {}
        for _, content in self._notes.iter_notes():
            parsed = parse_frontmatter(content)
            source_id = parsed.properties.get("source_id")
            if not isinstance(source_id, str) or not source_id.strip():
                continue
            annotations[source_id] = _annotation_view(parsed.properties, note_body(content))
        return annotations

    def _item_view(
        self,
        packet: SourcePacket,
        records: tuple[ExtractionRecord, ...],
        annotation: Mapping[str, str | None],
        note: ItemNote | None,
        visuals: tuple[VisualNote, ...] = (),
    ) -> dict[str, object]:
        saved = saved_index(packet)
        description = saved_str(saved, "desc")
        author = saved_str(saved, "author")
        collections = [collection.name for collection in packet.collections]
        display_title = _display_title(
            annotation["my_title"], packet.title, description, author, packet
        )
        snippet = _snippet_for(display_title, description)
        if snippet is not None and _is_hashtag_only(snippet):
            snippet = None
        artifacts = [
            _artifact_view(artifact, self._artifacts, self._uri_prefix)
            for artifact in packet.artifacts
        ]
        thumb_uri = next((entry["uri"] for entry in artifacts if entry["is_image"] is True), None)
        return {
            "source_id": packet.source_id,
            "capture_id": packet.capture_id,
            "title": packet.title,
            "display_title": display_title,
            "snippet": snippet,
            "marker": _marker(collections, author, packet.source.kind.value),
            "hashtags": _hashtags_for(description),
            "thumb_uri": thumb_uri,
            "platform": packet.source.platform,
            "kind": packet.source.kind.value,
            "external_id": packet.source.external_id,
            "canonical_url": packet.source.canonical_url,
            "captured_at": packet.captured_at.isoformat(),
            "status": packet.status.value,
            "media_state": _media_state(packet),
            "collections": collections,
            "author": author,
            "video_type": saved_str(saved, "type"),
            "post_created_at": saved_str(saved, "post_created_at"),
            "description": description,
            "stats": _stats_view(saved),
            "collector": {
                "actor_kind": packet.collector.actor_kind.value,
                "actor_id": packet.collector.actor_id,
                "method": packet.collector.method,
                "version": packet.collector.version,
            },
            "limitations": list(packet.limitations),
            "artifacts": artifacts,
            "derived": _derived_view(records),
            "annotation": dict(annotation),
            "summary": note.summary if note is not None else None,
            "value": note.value if note is not None else None,
            "topics": list(domain_topics(note)) if note is not None else [],
            "item_kind": note.kind if note is not None else None,
            "item_confidence": note.confidence if note is not None else None,
            "note_evidence": note.evidence if note is not None else None,
            "entities": list(note.entities) if note is not None else [],
            "mechanics": list(note.mechanics) if note is not None else [],
            "facts": list(note.facts) if note is not None else [],
            "links": list(note.links) if note is not None else [],
            "repositories": list(note.repositories) if note is not None else [],
            "needs_media": note.needs_media if note is not None else False,
            "described": note is not None,
            "visuals": [_visual_view(item) for item in visuals],
        }

    def _build_payload(
        self, source_packets: Iterable[SourcePacket] | None = None
    ) -> dict[str, object]:
        latest = latest_capture_per_source(
            source_packets if source_packets is not None else self._packets.iter_packets()
        )
        packets = sorted(
            latest.values(),
            key=lambda packet: (-packet.captured_at.timestamp(), packet.capture_id),
        )
        if self._limit is not None:
            packets = packets[: self._limit]
        annotations = self._build_annotations()
        notes = (
            {note.capture_id: note for note in self._item_notes.iter_all()}
            if self._item_notes is not None
            else {}
        )
        visuals: dict[str, tuple[VisualNote, ...]] = (
            _grouped(self._visual_notes.iter_all()) if self._visual_notes is not None else {}
        )
        items: list[dict[str, object]] = []
        status_counts: Counter[str] = Counter()
        collection_counts: Counter[str] = Counter()
        for packet in packets:
            records = (
                tuple(self._extractions.iter_for_capture(packet.capture_id))
                if self._extractions is not None
                else ()
            )
            annotation = annotations.get(packet.source_id, _EMPTY_ANNOTATION)
            items.append(
                self._item_view(
                    packet,
                    records,
                    annotation,
                    notes.get(packet.capture_id),
                    visuals.get(packet.capture_id, ()),
                )
            )
            status_counts[packet.status.value] += 1
            for collection in packet.collections:
                collection_counts[collection.name] += 1
        collections = [
            {"name": name, "count": count}
            for name, count in sorted(
                collection_counts.items(),
                key=lambda item: (-item[1], item[0].casefold()),
            )
        ]
        payload: dict[str, object] = {
            "schema_version": _SCHEMA_VERSION,
            "generated_at": self._clock().isoformat(),
            "generator": "sourcefolio",
            "generator_version": _GENERATOR_VERSION,
            "counts": {
                "sources": len(items),
                "complete": status_counts["complete"],
                "partial": status_counts["partial"],
            },
            "collections": collections,
            "items": items,
        }
        if self._registry is not None:
            payload["registry"] = registry_view(self._registry.build())
        return payload


def _visual_view(note: VisualNote) -> dict[str, object]:
    anchor = f"слайд {note.slide}" if note.slide is not None else f"кадр {note.frame_seconds:.0f} с"
    return {
        "anchor": anchor,
        "summary": note.summary[:300],
        "layout": note.layout[:300],
        "components": list(note.components)[:8],
        "palette": list(note.palette)[:6],
        "typography": note.typography[:200],
        "reusable": list(note.reusable)[:4],
        "quotes": list(note.text_quotes)[:3],
        "grounded": note.grounded,
        "limitations": list(note.limitations)[:2],
    }


def _grouped(notes: tuple[VisualNote, ...]) -> dict[str, tuple[VisualNote, ...]]:
    grouped: dict[str, list[VisualNote]] = {}
    for note in notes:
        grouped.setdefault(note.capture_id, []).append(note)
    return {
        capture_id: tuple(sorted(items, key=lambda note: note.frame_seconds))
        for capture_id, items in grouped.items()
    }


def _render_html(payload: dict[str, object]) -> str:
    data = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")
    return _HTML_TEMPLATE.replace("__SOURCEFOLIO_DATA__", data)


_HTML_TEMPLATE = """
<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sourcefolio — архив источников</title>
<link rel="icon" href="data:,">
<style>
:root {
  --bg: #f5f5f2;
  --surface: #ffffff;
  --surface-2: #efefe9;
  --border: #e6e6df;
  --border-strong: #d4d4cb;
  --text: #1a1a17;
  --text-muted: #61615a;
  --text-faint: #94948b;
  --accent: #4f46e5;
  --accent-soft: #edecfd;
  --complete: #15803d;
  --complete-soft: #e3f4e8;
  --partial: #b45309;
  --partial-soft: #fbeed6;
  --drop: #b91c1c;
  --drop-soft: #fdeaea;
  --c0: #4f46e5; --c1: #0d9488; --c2: #b45309; --c3: #be185d;
  --c4: #7c3aed; --c5: #047857; --c6: #0369a1; --c7: #a16207;
  --r-sm: 8px;
  --r: 14px;
  --shadow: 0 1px 2px rgba(20,20,18,.05), 0 6px 18px rgba(20,20,18,.06);
  --mono: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
    "Helvetica Neue", Arial, sans-serif;
  --serif: Georgia, "Times New Roman", serif;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #101010;
    --surface: #1a1a18;
    --surface-2: #232320;
    --border: #2b2b27;
    --border-strong: #3c3c36;
    --text: #ecece5;
    --text-muted: #a4a49a;
    --text-faint: #76766c;
    --accent: #8f96ff;
    --accent-soft: #1e2140;
    --complete: #6ee7a0;
    --complete-soft: #16301f;
    --partial: #f0b866;
    --partial-soft: #33260f;
    --drop: #f28b8b;
    --drop-soft: #3a1212;
    --c0: #8f96ff; --c1: #2dd4bf; --c2: #f0b866; --c3: #f472b6;
    --c4: #a78bfa; --c5: #34d399; --c6: #38bdf8; --c7: #facc15;
    --shadow: 0 1px 2px rgba(0,0,0,.4), 0 8px 22px rgba(0,0,0,.45);
  }
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0; background: var(--bg); color: var(--text);
  font-family: var(--sans); font-size: 15px; line-height: 1.45;
  -webkit-font-smoothing: antialiased;
}
body.drawer-open { overflow: hidden; }
.wrap { max-width: none; margin: 0 auto; padding: 0 20px; }
.topbar {
  position: sticky; top: 0; z-index: 20; background: var(--bg);
  border-bottom: 1px solid var(--border);
}
.topbar-inner {
  display: flex; align-items: center; gap: 18px;
  padding-top: 11px; padding-bottom: 11px; flex-wrap: wrap;
}
.brand { display: flex; align-items: center; gap: 10px; }
.brand-mark {
  width: 34px; height: 34px; border-radius: 9px;
  background: var(--text); color: var(--bg);
  display: grid; place-items: center; font-weight: 700; font-size: 12px;
}
h1 { font-family: var(--serif); font-size: 17px; margin: 0; font-weight: 600; }
.sub { margin: 1px 0 0; color: var(--text-muted); font-size: 11.5px; }
.search { position: relative; flex: 1 1 240px; min-width: 170px; }
.search svg {
  position: absolute; left: 11px; top: 50%; transform: translateY(-50%);
  width: 14px; height: 14px; color: var(--text-faint); pointer-events: none;
}
.search input {
  width: 100%; padding: 8px 13px 8px 32px; font: inherit; font-size: 13.5px;
  border: 1px solid var(--border-strong); border-radius: 9px;
  background: var(--surface); color: var(--text);
}
.search input:focus { outline: 2px solid var(--accent); outline-offset: 1px; }
.vswitch {
  display: inline-flex; gap: 2px; padding: 2px; flex-shrink: 0;
  border: 1px solid var(--border); border-radius: 999px; background: var(--surface);
}
.vswitch button {
  font: inherit; font-size: 12.5px; padding: 5px 14px; border-radius: 999px;
  border: none; background: transparent; color: var(--text-muted); cursor: pointer;
}
.vswitch button:hover { color: var(--text); }
.vswitch button[aria-pressed="true"] { background: var(--accent-soft); color: var(--text); }
main.wrap { padding-top: 12px; padding-bottom: 80px; }
main.wrap[hidden] { display: none; }
.chipbar { display: flex; gap: 7px; flex-wrap: wrap; padding: 2px 0 10px; }
.chip {
  display: inline-flex; align-items: center; gap: 6px; flex-shrink: 0;
  padding: 5px 11px; border-radius: 999px; border: 1px solid var(--border);
  background: var(--surface); color: var(--text-muted); font-size: 12px;
  white-space: nowrap; cursor: pointer; font-family: inherit;
}
.chip:hover { border-color: var(--border-strong); color: var(--text); }
.chip[aria-pressed="true"] {
  border-color: var(--accent); background: var(--accent-soft); color: var(--text);
}
.chip .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--accent); }
.chip .n { color: var(--text-faint); font-variant-numeric: tabular-nums; }
.filters {
  display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 10px;
}
.filters label {
  display: flex; align-items: center; gap: 5px;
  font-size: 12px; color: var(--text-muted);
}
.filters select {
  font: inherit; font-size: 12.5px; padding: 5px 8px; min-width: 118px;
  border: 1px solid var(--border-strong); border-radius: 7px;
  background: var(--surface); color: var(--text);
}
.result-count { margin-left: auto; font-size: 12px; color: var(--text-faint); }
.triage {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  margin: 0 0 12px; font-size: 12px; color: var(--text-muted);
}
.triage .label { color: var(--text-faint); }
.triage .remaining { font-weight: 600; color: var(--text); font-variant-numeric: tabular-nums; }
.tstat {
  display: inline-flex; align-items: center; gap: 5px; padding: 3px 9px;
  border-radius: 999px; border: 1px solid var(--border); background: var(--surface);
  color: var(--text-muted); font: inherit; font-size: 11.5px; cursor: pointer;
}
.tstat:hover { border-color: var(--border-strong); color: var(--text); }
.tstat[aria-pressed="true"] { border-color: var(--accent); background: var(--accent-soft); }
.tstat .n { color: var(--text-faint); font-variant-numeric: tabular-nums; }
.tstat .sw { width: 7px; height: 7px; border-radius: 50%; }
.tstat.keep .sw { background: var(--complete); }
.tstat.drop .sw { background: var(--drop); }
.tstat.done .sw { background: var(--accent); }
.tstat.inbox .sw { background: var(--partial); }
.triage-hint { font-size: 11.5px; color: var(--text-faint); font-family: var(--mono); }
.pmeta {
  display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 6px;
  font-size: 11px; color: var(--text-faint);
}
.pcount { font-variant-numeric: tabular-nums; }
.pfit {
  font-size: 10.5px; padding: 1px 7px; border-radius: 999px;
  border: 1px solid var(--border); background: var(--surface-2);
}
.pfit.high {
  color: var(--accent); background: var(--accent-soft); border-color: var(--accent);
}
.pfit.medium {
  color: var(--partial); background: var(--partial-soft); border-color: var(--partial);
}
.pfit.low { color: var(--text-faint); }
.obadge { font-size: 10.5px; font-weight: 600; padding: 1px 7px; border-radius: 999px; }
.obadge.accepted { color: var(--complete); background: var(--complete-soft); }
.obadge.rejected { color: var(--drop); background: var(--drop-soft); }
.obadge.deferred { color: var(--partial); background: var(--partial-soft); }
.obadge.inbox { color: var(--text-faint); background: var(--surface-2); }
.pquote {
  margin: 6px 0 0; font-size: 11.5px; color: var(--text-muted);
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.grid {
  display: grid; gap: 14px;
  grid-template-columns: repeat(auto-fill, minmax(252px, 1fr));
  align-items: start;
}
.group-head {
  grid-column: 1 / -1; position: sticky; top: 57px; z-index: 3;
  display: flex; align-items: baseline; gap: 8px;
  padding: 6px 2px 5px; margin-top: 4px;
  font-size: 12px; font-weight: 700; letter-spacing: .02em;
  background: color-mix(in srgb, var(--bg) 92%, transparent);
  backdrop-filter: blur(6px);
  border-bottom: 1px solid var(--border);
}
.group-head .n { color: var(--text-faint); font-weight: 400; }
.card {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--r); overflow: hidden; position: relative;
  transition: border-color .15s ease, box-shadow .15s ease, transform .15s ease;
  cursor: pointer;
}
.card:hover {
  border-color: var(--border-strong); box-shadow: var(--shadow);
  transform: translateY(-1px);
}
.card:focus-within { border-color: var(--border-strong); }
.card:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.thumb {
  position: relative; aspect-ratio: 16 / 9; width: 100%;
  background: var(--surface-2); overflow: hidden;
}
.thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
.thumb.ph {
  display: grid; place-items: center;
  background:
    repeating-linear-gradient(135deg,
      color-mix(in srgb, var(--accent) 9%, transparent) 0 12px,
      transparent 12px 24px),
    linear-gradient(150deg,
      color-mix(in srgb, var(--accent) 22%, var(--surface-2)),
      color-mix(in srgb, var(--accent) 7%, var(--surface-2)));
}
.ph-letter {
  font-family: var(--serif); font-size: 46px; font-weight: 700;
  color: color-mix(in srgb, var(--accent) 70%, var(--text));
  opacity: .85; line-height: 1;
}
.kind-tag {
  position: absolute; left: 8px; bottom: 8px;
  font-size: 10px; font-weight: 600; letter-spacing: .03em;
  padding: 2px 7px; border-radius: 6px;
  background: rgba(0,0,0,.55); color: #fff; backdrop-filter: blur(3px);
}
.status-dot {
  position: absolute; right: 8px; top: 8px; width: 9px; height: 9px;
  border-radius: 50%; box-shadow: 0 0 0 2px rgba(0,0,0,.25);
}
.status-dot.keep { background: var(--complete); }
.status-dot.done { background: var(--accent); }
.status-dot.drop { background: var(--drop); }
.status-dot.partial { background: var(--partial); }
.body { padding: 10px 12px 12px; }
.title {
  font-size: 13.5px; font-weight: 600; margin: 0; line-height: 1.3;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden; overflow-wrap: anywhere;
}
.meta {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  row-gap: 2px; margin-top: 5px; font-size: 11.5px; color: var(--text-faint);
}
.meta > span:first-child {
  min-width: 0; overflow: hidden; text-overflow: ellipsis; max-width: 100%;
}
.meta-item { display: inline-flex; align-items: center; gap: 3px; }
.meta-item svg { width: 12px; height: 12px; }
.stat { font-variant-numeric: tabular-nums; }
.tags { display: flex; gap: 4px; flex-wrap: wrap; margin-top: 6px; }
.tag {
  font-size: 10.5px; padding: 1px 6px; border-radius: 5px;
  background: var(--surface-2); color: var(--text-muted);
}
.tag.more { color: var(--text-faint); }
.tag.topic { background: var(--accent-soft); color: var(--accent); }
.summary {
  margin: 6px 0 0; font-size: 12px; line-height: 1.35; color: var(--text-muted);
  display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;
}
.nd-badge {
  display: inline-block; margin-top: 6px; font-size: 10px; padding: 1px 6px;
  border-radius: 5px; border: 1px dashed var(--line); color: var(--text-faint);
}
.dknow { border-left: 2px solid var(--accent); padding-left: 10px; }
.dknow p { margin: 4px 0 0; font-size: 13px; line-height: 1.45; }
.dquote {
  margin: 6px 0 0; padding: 6px 10px; border-radius: 7px; font-size: 12px;
  background: var(--surface-2); color: var(--text-muted); border-left: 2px solid var(--line);
}
.pwhy { margin: 6px 0 0; font-size: 12px; color: var(--text-muted); }
.cgroup { margin: 10px 0 0; font-size: 13px; letter-spacing: .02em; color: var(--text-muted); }
.check { flex-direction: row; align-items: center; gap: 6px; }
.why {
  margin: 6px 0 0; font-size: 11.5px; padding: 4px 8px; border-radius: 7px;
  background: var(--accent-soft); color: var(--accent);
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
}
.side {
  position: absolute; right: 8px; top: 8px; display: flex; gap: 3px;
  opacity: 0; transition: opacity .15s ease;
}
.card:hover .side, .card:focus-within .side { opacity: 1; }
.card.has-dot .side { top: 24px; }
.icon-btn {
  width: 28px; height: 28px; border-radius: 8px; display: grid; place-items: center;
  background: rgba(0,0,0,.5); color: #fff; text-decoration: none;
  backdrop-filter: blur(3px); border: none; cursor: pointer; padding: 0;
}
.icon-btn:hover { background: var(--accent); }
.icon-btn svg { width: 14px; height: 14px; }
.empty { color: var(--text-faint); text-align: center; padding: 48px 0; grid-column: 1 / -1; }
.show-more {
  display: block; margin: 18px auto 0; padding: 9px 18px; font: inherit; font-size: 13px;
  border: 1px solid var(--border-strong); border-radius: 10px;
  background: var(--surface); color: var(--text); cursor: pointer;
}
.show-more:hover { border-color: var(--accent); }
.show-more[hidden] { display: none; }
.backdrop {
  position: fixed; inset: 0; z-index: 40; background: rgba(20,20,18,.34);
  animation: fade .16s ease;
}
.backdrop[hidden] { display: none; }
@keyframes fade { from { opacity: 0; } to { opacity: 1; } }
@keyframes slide {
  from { transform: translateX(24px); opacity: .25; }
  to { transform: none; opacity: 1; }
}
.drawer {
  position: fixed; top: 0; right: 0; z-index: 50;
  display: flex; flex-direction: column;
  width: 46vw; min-width: 380px; max-width: 560px; height: 100vh;
  background: var(--surface); border-left: 1px solid var(--border-strong);
  box-shadow: -10px 0 36px rgba(20,20,18,.16);
  animation: slide .18s ease;
}
.drawer[hidden] { display: none; }
.drawer-head {
  flex: 0 0 auto; display: flex; align-items: center; gap: 6px;
  padding: 9px 12px; border-bottom: 1px solid var(--border);
}
.drawer-head .nav {
  width: 30px; height: 30px; border-radius: 8px; display: grid; place-items: center;
  border: 1px solid var(--border); background: var(--surface); color: var(--text-muted);
  cursor: pointer; padding: 0;
}
.drawer-head .nav:hover { border-color: var(--border-strong); color: var(--text); }
.drawer-head .nav:disabled { opacity: .35; cursor: default; }
.drawer-head .nav svg { width: 15px; height: 15px; }
.drawer-title { font-size: 12px; color: var(--text-faint); margin-left: 4px; }
.drawer-count {
  margin-left: auto; font-size: 11.5px; color: var(--text-faint);
  font-variant-numeric: tabular-nums;
}
.drawer-body { flex: 1 1 auto; overflow-y: auto; overscroll-behavior: contain; }
.dcover-wrap { background: var(--surface-2); display: grid; place-items: center; }
.dcover { display: block; max-width: 100%; max-height: 58vh; width: auto; height: auto; }
.dcover.ph {
  width: 100%; height: 210px; display: grid; place-items: center;
  background:
    repeating-linear-gradient(135deg,
      color-mix(in srgb, var(--accent) 9%, transparent) 0 12px,
      transparent 12px 24px),
    linear-gradient(150deg,
      color-mix(in srgb, var(--accent) 22%, var(--surface-2)),
      color-mix(in srgb, var(--accent) 7%, var(--surface-2)));
}
.dsec { padding: 13px 16px; border-bottom: 1px solid var(--border); }
.dsec:last-child { border-bottom: none; }
.dtitle {
  font-family: var(--serif); font-size: 18px; line-height: 1.28;
  margin: 0 0 5px; font-weight: 600; overflow-wrap: anywhere;
}
.dmeta { display: flex; gap: 10px; flex-wrap: wrap; font-size: 12px; color: var(--text-faint); }
.dtags { display: flex; gap: 4px; flex-wrap: wrap; margin-top: 8px; }
.ddesc {
  margin: 0; font-size: 13.5px; line-height: 1.5;
  white-space: pre-wrap; overflow-wrap: anywhere;
}
.dactions { display: flex; gap: 8px; flex-wrap: wrap; }
.btn {
  display: inline-flex; align-items: center; gap: 6px; padding: 7px 13px;
  border-radius: 9px; border: 1px solid var(--border-strong); background: var(--surface);
  color: var(--text); font: inherit; font-size: 12.5px; text-decoration: none; cursor: pointer;
}
.btn:hover { border-color: var(--accent); }
.btn.primary { background: var(--text); border-color: var(--text); color: var(--bg); }
.btn.primary:hover { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn svg { width: 14px; height: 14px; }
.triage-buttons { display: flex; gap: 6px; flex-wrap: wrap; }
.tbtn {
  padding: 6px 13px; border-radius: 9px; border: 1px solid var(--border-strong);
  background: var(--surface); color: var(--text-muted); font: inherit; font-size: 12.5px;
  cursor: pointer;
}
.tbtn:hover { border-color: var(--text-muted); color: var(--text); }
.tbtn[aria-pressed="true"] { color: var(--text); border-color: var(--text-muted); }
.tbtn.keep[aria-pressed="true"] {
  background: var(--complete-soft); color: var(--complete); border-color: var(--complete);
}
.tbtn.drop[aria-pressed="true"] {
  background: var(--drop-soft); color: var(--drop); border-color: var(--drop);
}
.tbtn.done[aria-pressed="true"] {
  background: var(--accent-soft); color: var(--accent); border-color: var(--accent);
}
.tbtn[disabled] { opacity: .45; cursor: not-allowed; }
.tbtn.acc[aria-pressed="true"] {
  background: var(--complete-soft); color: var(--complete); border-color: var(--complete);
}
.tbtn.rej[aria-pressed="true"] {
  background: var(--drop-soft); color: var(--drop); border-color: var(--drop);
}
.tbtn.def[aria-pressed="true"] {
  background: var(--partial-soft); color: var(--partial); border-color: var(--partial);
}
.cmen {
  border: 1px solid var(--border); border-radius: var(--r-sm);
  padding: 8px 10px; margin: 0 0 8px; background: var(--surface-2);
}
.cmen blockquote { margin: 0 0 6px; font-size: 12.5px; }
.cmen blockquote p { margin: 0; }
.cmen .src {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  font-size: 11px; color: var(--text-faint);
}
.field { display: flex; flex-direction: column; gap: 4px; margin-top: 9px; }
.field span {
  font-size: 10px; text-transform: uppercase; letter-spacing: .06em;
  color: var(--text-faint); font-weight: 700;
}
.field input, .field textarea {
  font: inherit; font-size: 13px; padding: 7px 9px;
  border: 1px solid var(--border-strong); border-radius: 8px;
  background: var(--bg); color: var(--text); width: 100%;
}
.field input:focus, .field textarea:focus {
  outline: 2px solid var(--accent); outline-offset: 1px;
}
.field textarea { resize: vertical; min-height: 62px; }
.save-row { display: flex; align-items: center; gap: 10px; margin-top: 9px; }
.save-note { font-size: 11.5px; color: var(--text-faint); }
.save-note.err { color: var(--drop); }
.block h3 {
  font-size: 10px; text-transform: uppercase; letter-spacing: .06em;
  color: var(--text-faint); margin: 0 0 6px; font-weight: 700;
}
.kv {
  display: grid; grid-template-columns: minmax(0, 110px) minmax(0, 1fr);
  gap: 3px 10px; margin: 0; font-size: 12.5px;
}
.kv dt { color: var(--text-faint); }
.kv dd { margin: 0; font-family: var(--mono); font-size: 11.5px; overflow-wrap: anywhere; }
.kv dd a { color: var(--accent); }
.hint { margin: 0; font-size: 12px; color: var(--text-faint); }
.limitations { margin: 0; padding-left: 16px; font-size: 12.5px; color: var(--text-muted); }
.artifacts {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(140px, 1fr)); gap: 8px;
}
.artifact {
  border: 1px solid var(--border); border-radius: var(--r-sm);
  overflow: hidden; background: var(--surface-2);
}
.art-media { display: block; width: 100%; max-height: 170px; object-fit: cover; background: #000; }
.art-meta { padding: 6px 8px; display: flex; flex-direction: column; gap: 2px; }
.art-role { font-size: 11.5px; font-weight: 600; }
.art-sub { font-size: 10.5px; color: var(--text-faint); font-family: var(--mono); }
.art-link { font-size: 11.5px; color: var(--accent); margin-top: 2px; }
.excerpt {
  border: 1px solid var(--border); border-radius: var(--r-sm);
  padding: 8px 10px; margin-bottom: 6px; background: var(--surface-2);
}
.excerpt-head {
  display: flex; gap: 9px; flex-wrap: wrap; margin-bottom: 4px;
  font-size: 10.5px; color: var(--text-faint); font-family: var(--mono);
}
.excerpt-kind { color: var(--accent); font-weight: 600; }
.excerpt-text { margin: 0; font-size: 12.5px; white-space: pre-wrap; }
@media (max-width: 860px) {
  .drawer { width: 100vw; max-width: none; min-width: 0; }
}
@media (max-width: 620px) {
  .grid { grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 10px; }
  .kv { grid-template-columns: 1fr; }
  h1 { font-size: 15px; }
}
</style>
</head>
<body>
<header class="topbar">
  <div class="wrap topbar-inner">
    <div class="brand">
      <span class="brand-mark">SF</span>
      <div>
        <h1>Архив источников</h1>
        <p class="sub" id="summary"></p>
      </div>
    </div>
    <div class="vswitch" id="view-switch" role="group" aria-label="Представление">
      <button type="button" id="v-archive" data-view="archive"
        aria-pressed="true">Архив</button>
      <button type="button" id="v-projects" data-view="projects"
        aria-pressed="false">Проекты</button>
    </div>
    <div class="search">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <circle cx="11" cy="11" r="8"></circle>
        <path d="M21 21l-4.3-4.3"></path>
      </svg>
      <input id="q" type="search" autocomplete="off"
        placeholder="Поиск: название, автор, коллекция…">
    </div>
  </div>
</header>
<main class="wrap" id="view-archive">
  <nav class="chipbar" id="chipbar" aria-label="Коллекции"></nav>
  <div class="filters">
    <label>Коллекция
      <select id="f-collection"><option value="">Любые</option></select>
    </label>
    <label>Тип
      <select id="f-kind"><option value="">Любые</option></select>
    </label>
    <label>Статус
      <select id="f-status">
        <option value="">Любые</option>
        <option value="complete">полные</option>
        <option value="partial">частичные</option>
      </select>
    </label>
    <label>Мой статус
      <select id="f-note-status">
        <option value="">Любые</option>
        <option value="inbox">inbox</option>
        <option value="keep">keep</option>
        <option value="drop">drop</option>
        <option value="done">done</option>
      </select>
    </label>
    <label>Описание
      <select id="f-described">
        <option value="">Любые</option>
        <option value="described">описанные</option>
        <option value="undescribed">без описания</option>
      </select>
    </label>
    <label>Сортировка
      <select id="f-sort">
        <option value="post-desc">сначала свежие посты</option>
        <option value="post-asc">сначала старые посты</option>
        <option value="likes-desc">по лайкам</option>
        <option value="plays-desc">по просмотрам</option>
        <option value="saved-desc">по дате сохранения</option>
        <option value="title-asc">по названию</option>
      </select>
    </label>
    <label>Группировка
      <select id="f-group">
        <option value="">без группировки</option>
        <option value="collection">по коллекции</option>
        <option value="month">по месяцу поста</option>
        <option value="author">по автору</option>
        <option value="status">по статусу разбора</option>
      </select>
    </label>
    <span class="result-count" id="result-count"></span>
  </div>
  <div class="triage" id="triage"></div>
  <div id="grid" class="grid"></div>
  <button id="show-more" class="show-more" hidden></button>
</main>
<main class="wrap" id="view-projects" hidden>
  <div class="filters">
    <label>Проект
      <select id="p-project"></select>
    </label>
    <label class="check">Показывать low
      <input type="checkbox" id="p-show-low">
    </label>
    <span class="result-count" id="p-result-count"></span>
  </div>
  <div id="p-grid" class="grid"></div>
</main>
<div id="backdrop" class="backdrop" hidden></div>
<aside id="drawer" class="drawer" role="dialog" aria-modal="true" hidden></aside>
<script id="sourcefolio-data" type="application/json">__SOURCEFOLIO_DATA__</script>
<script>
(function () {
  var data = JSON.parse(document.getElementById('sourcefolio-data').textContent);
  var NS = 'http://www.w3.org/2000/svg';
  var CHUNK = 120;
  var STEP = 240;
  var CAN_WRITE = location.protocol === 'http:' || location.protocol === 'https:';
  var SORT_KEY = 'sf.sort';
  var GROUP_KEY = 'sf.group';
  var VIEW_KEY = 'sf.view';
  var PROJECT_KEY = 'sf.project';
  var USER_KEY = 'sf.user';
  var COLLATOR = new Intl.Collator('ru', { sensitivity: 'base' });

  var grid = document.getElementById('grid');
  var q = document.getElementById('q');
  var chipbar = document.getElementById('chipbar');
  var triageBar = document.getElementById('triage');
  var drawer = document.getElementById('drawer');
  var backdrop = document.getElementById('backdrop');
  var fCollection = document.getElementById('f-collection');
  var fKind = document.getElementById('f-kind');
  var fStatus = document.getElementById('f-status');
  var fNoteStatus = document.getElementById('f-note-status');
  var fDescribed = document.getElementById('f-described');
  var fSort = document.getElementById('f-sort');
  var fGroup = document.getElementById('f-group');
  var resultCount = document.getElementById('result-count');
  var showMore = document.getElementById('show-more');
  var summary = document.getElementById('summary');
  var viewSwitch = document.getElementById('view-switch');
  var viewArchive = document.getElementById('view-archive');
  var viewProjects = document.getElementById('view-projects');
  var pProject = document.getElementById('p-project');
  var pShowLow = document.getElementById('p-show-low');
  var pGrid = document.getElementById('p-grid');
  var pResultCount = document.getElementById('p-result-count');

  var KIND_LABELS = {
    video: 'видео', slideshow: 'слайдшоу', web_page: 'страница',
    repository: 'репозиторий', document: 'документ', text: 'текст', other: 'прочее'
  };
  var STATUS_LABELS = {
    inbox: 'в инбоксе', keep: 'оставить', drop: 'не нужно', done: 'разобрано',
    none: 'без пометки'
  };
  var CAND_KIND_LABELS = {
    tool: 'инструмент', library: 'библиотека', service: 'сервис',
    technique: 'техника', pattern: 'паттерн', model: 'модель', dataset: 'датасет',
    repository: 'репозиторий', topic: 'тема', other: 'прочее'
  };
  var FIT_LABELS = { high: 'высокий', medium: 'средний', low: 'низкий' };
  var CANDIDATE_STATUS_LABELS = {
    inbox: 'в инбоксе', accepted: 'принят', rejected: 'отклонён', deferred: 'отложен'
  };
  var DECISIONS = [
    { status: 'accepted', label: 'Принять', cls: 'acc' },
    { status: 'deferred', label: 'Отложить', cls: 'def' },
    { status: 'rejected', label: 'Отклонить', cls: 'rej' },
    { status: 'inbox', label: '\u0412 инбокс', cls: 'inbox' }
  ];
  var MONTHS = ['январь', 'февраль', 'март', 'апрель', 'май', 'июнь', 'июль',
    'август', 'сентябрь', 'октябрь', 'ноябрь', 'декабрь'];
  var STATUS_ORDER = { '': 0, inbox: 1, keep: 2, done: 3, drop: 4 };
  var PATHS = {
    calendar: 'M8 2v4M16 2v4M3 10h18' +
      'M5 4h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z',
    play: 'M7 4v16l12-8z',
    heart: 'M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.6l-1-1' +
      'a5.5 5.5 0 0 0-7.8 7.8l1 1L12 21l7.8-7.6 1-1a5.5 5.5 0 0 0 0-7.8z',
    external: 'M15 3h6v6M10 14 21 3' +
      'M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6',
    share: 'M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8' +
      'M16 6l-4-4-4 4M12 2v13',
    close: 'M6 6l12 12M18 6L6 18',
    left: 'M15 6l-6 6 6 6',
    right: 'M9 6l6 6-6 6'
  };

  var state = { shown: CHUNK, openId: null, list: [], index: -1, candidateId: null,
    view: 'archive', projectId: null };
  var cards = {};
  var chipEls = [];

  function kindLabel(k) { return KIND_LABELS[k] || k; }
  function statusLabel(s) { return STATUS_LABELS[s || 'none'] || s; }
  function candKindLabel(k) { return CAND_KIND_LABELS[k] || k; }
  function fitLabel(f) { return FIT_LABELS[f] || f; }
  function candidateStatusLabel(o) { return CANDIDATE_STATUS_LABELS[o] || o; }

  function icon(name) {
    var s = document.createElementNS(NS, 'svg');
    s.setAttribute('viewBox', '0 0 24 24');
    s.setAttribute('fill', 'none');
    s.setAttribute('stroke', 'currentColor');
    s.setAttribute('stroke-width', '2');
    s.setAttribute('stroke-linecap', 'round');
    s.setAttribute('stroke-linejoin', 'round');
    s.setAttribute('aria-hidden', 'true');
    var p = document.createElementNS(NS, 'path');
    p.setAttribute('d', PATHS[name]);
    s.appendChild(p);
    return s;
  }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) { n.className = cls; }
    if (text != null) { n.textContent = text; }
    return n;
  }

  function fmtDate(iso) {
    if (!iso) { return ''; }
    var d = new Date(iso);
    if (isNaN(d.getTime())) { return iso; }
    return d.toISOString().slice(0, 10);
  }

  function fmtSize(bytes) {
    if (bytes == null) { return ''; }
    if (bytes < 1024) { return bytes + ' B'; }
    if (bytes < 1048576) { return (bytes / 1024).toFixed(1) + ' KB'; }
    return (bytes / 1048576).toFixed(1) + ' MB';
  }

  function fmtInt(n) {
    if (n == null) { return ''; }
    if (n >= 1000000) { return (n / 1000000).toFixed(1) + 'M'; }
    if (n >= 1000) { return (n / 1000).toFixed(1) + 'K'; }
    return String(n);
  }

  function accentKey(item) {
    return (item.collections && item.collections[0]) || item.author || item.kind || '';
  }

  function accentVar(key) {
    var h = 0;
    for (var i = 0; i < key.length; i++) { h = (h * 31 + key.charCodeAt(i)) >>> 0; }
    return 'var(--c' + (h % 8) + ')';
  }

  function metaItem(name, text) {
    var n = el('span', 'meta-item');
    n.appendChild(icon(name));
    n.appendChild(el('span', 'stat', text));
    return n;
  }

  function addKV(dl, key, value) {
    dl.appendChild(el('dt', null, key));
    dl.appendChild(el('dd', null, value));
  }

  function addLink(dl, key, url) {
    dl.appendChild(el('dt', null, key));
    var dd = el('dd');
    var a = el('a', null, url);
    a.href = url;
    a.target = '_blank';
    a.rel = 'noopener';
    dd.appendChild(a);
    dl.appendChild(dd);
  }

  function annotation(item) { return item.annotation || {}; }

  function statusDot(item) {
    var ann = annotation(item);
    if (ann.status && ann.status !== 'inbox') { return ann.status; }
    if (item.media_state === 'partial') { return 'partial'; }
    return null;
  }

  function timeValue(item, key) {
    var raw = key === 'post-desc' || key === 'post-asc'
      ? item.post_created_at : item.captured_at;
    if (!raw) { return null; }
    var ms = Date.parse(raw);
    return isNaN(ms) ? null : ms;
  }

  function sortMetric(item, key) {
    if (key === 'likes-desc') {
      return item.stats && item.stats.likes != null ? item.stats.likes : null;
    }
    if (key === 'plays-desc') {
      return item.stats && item.stats.plays != null ? item.stats.plays : null;
    }
    return timeValue(item, key);
  }

  function compare(a, b) {
    var key = fSort.value;
    if (key === 'title-asc') {
      return COLLATOR.compare(a.display_title, b.display_title);
    }
    var av = sortMetric(a, key);
    var bv = sortMetric(b, key);
    if (av === null && bv === null) {
      return COLLATOR.compare(a.display_title, b.display_title);
    }
    if (av === null) { return 1; }
    if (bv === null) { return -1; }
    if (av === bv) { return COLLATOR.compare(a.display_title, b.display_title); }
    if (key === 'post-asc') { return av < bv ? -1 : 1; }
    return av > bv ? -1 : 1;
  }

  function monthLabel(raw) {
    var parts = raw.split('-');
    var index = parseInt(parts[1], 10) - 1;
    if (index < 0 || index > 11) { return raw; }
    return MONTHS[index] + ' ' + parts[0];
  }

  function groupKey(item) {
    var mode = fGroup.value;
    if (mode === 'collection') { return item.collections[0] || ''; }
    if (mode === 'month') {
      return item.post_created_at ? item.post_created_at.slice(0, 7) : '';
    }
    if (mode === 'author') { return item.author || ''; }
    if (mode === 'status') { return annotation(item).status || ''; }
    return '';
  }

  function groupLabel(raw) {
    var mode = fGroup.value;
    if (mode === 'month') { return raw ? monthLabel(raw) : 'без даты'; }
    if (mode === 'status') { return statusLabel(raw); }
    if (mode === 'collection') { return raw || 'без коллекции'; }
    if (mode === 'author') { return raw ? '@' + raw : 'без автора'; }
    return raw;
  }

  function groupOrder(items) {
    var counts = {};
    var keys = [];
    items.forEach(function (it) {
      var key = groupKey(it);
      if (counts[key] == null) {
        counts[key] = 0;
        keys.push(key);
      }
      counts[key] += 1;
    });
    var mode = fGroup.value;
    keys.sort(function (a, b) {
      if (mode === 'status') { return STATUS_ORDER[a] - STATUS_ORDER[b]; }
      if (mode === 'month') { return a < b ? 1 : a > b ? -1 : 0; }
      if (counts[b] !== counts[a]) { return counts[b] - counts[a]; }
      return COLLATOR.compare(a, b);
    });
    var index = {};
    keys.forEach(function (key, position) { index[key] = position; });
    return { counts: counts, index: index };
  }

  function compareGrouped(order, a, b) {
    var ia = order.index[groupKey(a)];
    var ib = order.index[groupKey(b)];
    if (ia !== ib) { return ia - ib; }
    return compare(a, b);
  }

  function buildCard(item) {
    var ann = annotation(item);
    var card = el('article', 'card');
    card.style.setProperty('--accent', accentVar(accentKey(item)));

    var thumb = el('div', 'thumb' + (item.thumb_uri ? '' : ' ph'));
    card._thumb = thumb;
    if (item.thumb_uri) {
      var img = el('img');
      img.src = item.thumb_uri;
      img.alt = item.display_title;
      img.loading = 'lazy';
      thumb.appendChild(img);
    } else {
      thumb.appendChild(el('span', 'ph-letter', item.marker));
    }
    thumb.appendChild(el('span', 'kind-tag', kindLabel(item.kind)));
    var dot = statusDot(item);
    if (dot) {
      card.classList.add('has-dot');
      card._dot = el('span', 'status-dot ' + dot);
      thumb.appendChild(card._dot);
    }

    var side = el('div', 'side');
    if (item.canonical_url) {
      var open = el('a', 'icon-btn');
      open.href = item.canonical_url;
      open.target = '_blank';
      open.rel = 'noopener';
      open.title = 'открыть в TikTok';
      open.appendChild(icon('external'));
      side.appendChild(open);
      var share = el('a', 'icon-btn');
      share.href = 'https://t.me/share/url?url=' +
        encodeURIComponent(item.canonical_url) + '&text=' +
        encodeURIComponent(item.display_title);
      share.target = '_blank';
      share.rel = 'noopener';
      share.title = 'поделиться';
      share.appendChild(icon('share'));
      side.appendChild(share);
    }
    thumb.appendChild(side);

    var body = el('div', 'body');
    body.appendChild(el('h2', 'title', item.display_title));
    var meta = el('div', 'meta');
    if (item.author && item.display_title !== '@' + item.author) {
      meta.appendChild(el('span', 'meta-item', '@' + item.author));
    }
    if (item.post_created_at) {
      meta.appendChild(metaItem('calendar', fmtDate(item.post_created_at)));
    }
    if (item.stats.plays != null) { meta.appendChild(metaItem('play', fmtInt(item.stats.plays))); }
    if (item.stats.likes != null) { meta.appendChild(metaItem('heart', fmtInt(item.stats.likes))); }
    if (meta.childNodes.length) { body.appendChild(meta); }
    if (item.summary) { body.appendChild(el('p', 'summary', item.summary)); }
    var topics = item.topics || [];
    if (topics.length) {
      var chips = el('div', 'tags');
      topics.slice(0, 4).forEach(function (t) {
        chips.appendChild(el('span', 'tag topic', t));
      });
      body.appendChild(chips);
    } else if (item.hashtags.length) {
      var tags = el('div', 'tags');
      item.hashtags.slice(0, 3).forEach(function (t) {
        tags.appendChild(el('span', 'tag', '#' + t));
      });
      if (item.hashtags.length > 3) {
        tags.appendChild(el('span', 'tag more', '+' + (item.hashtags.length - 3)));
      }
      body.appendChild(tags);
    }
    if (!item.described) { body.appendChild(el('span', 'nd-badge', 'не описано')); }
    else if (item.needs_media) { body.appendChild(el('span', 'nd-badge', 'нужны медиа')); }
    if (ann.why_saved) { body.appendChild(el('p', 'why', ann.why_saved)); }

    card.appendChild(thumb);
    card.appendChild(body);

    card.tabIndex = 0;
    card.addEventListener('click', function (e) {
      if (e.target.closest('a')) { return; }
      openDrawer(item.source_id);
    });
    card.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        openDrawer(item.source_id);
      }
    });
    cards[item.source_id] = card;
    return card;
  }

  function syncDot(item, card) {
    var next = statusDot(item);
    if (card._dot) {
      if (next) {
        card._dot.className = 'status-dot ' + next;
      } else {
        card._dot.parentNode.removeChild(card._dot);
        card._dot = null;
        card.classList.remove('has-dot');
      }
    } else if (next) {
      card._dot = el('span', 'status-dot ' + next);
      card._thumb.appendChild(card._dot);
      card.classList.add('has-dot');
    }
  }

  function projectsList() {
    return (data.registry && data.registry.projects) || [];
  }

  function projectById(id) {
    var list = projectsList();
    for (var i = 0; i < list.length; i++) {
      if (list[i].project_id === id) { return list[i]; }
    }
    return null;
  }

  function candidateById(id) {
    var list = projectsList();
    for (var i = 0; i < list.length; i++) {
      var candidates = list[i].candidates || [];
      for (var j = 0; j < candidates.length; j++) {
        if (candidates[j].candidate_id === id) { return candidates[j]; }
      }
    }
    return null;
  }

  function candidatesForSource(sourceId) {
    var out = [];
    var projects = (data.registry && data.registry.projects) || [];
    projects.forEach(function (p) {
      (p.candidates || []).forEach(function (c) {
        (c.mentions || []).forEach(function (m) {
          if (m.source_id === sourceId) {
            out.push({ project: p.name || p.project_id, cand: c, mention: m });
          }
        });
      });
    });
    return out;
  }

  function currentCandidate() {
    return state.candidateId ? candidateById(state.candidateId) : null;
  }

  function currentUser() {
    var stored = null;
    try { stored = localStorage.getItem(USER_KEY); } catch (e) { stored = null; }
    return stored && stored.trim() ? stored.trim() : '';
  }

  function buildCandidateCard(cand) {
    var card = el('article', 'card');
    var body = el('div', 'body');
    body.appendChild(el('h2', 'title', cand.title));
    var meta = el('div', 'pmeta');
    meta.appendChild(el('span', 'tag', candKindLabel(cand.kind)));
    meta.appendChild(el('span', 'pfit ' + cand.fit, 'фит: ' + fitLabel(cand.fit)));
    meta.appendChild(el('span', 'pcount', cand.mention_count + ' упом.'));
    meta.appendChild(el('span', 'obadge ' + cand.status, candidateStatusLabel(cand.status)));
    if (cand.stale) {
      meta.appendChild(el('span', 'tag', 'устарел'));
    }
    body.appendChild(meta);
    if (cand.reason) { body.appendChild(el('p', 'pwhy', cand.reason)); }
    if (cand.mentions.length) {
      body.appendChild(el('p', 'pquote', cand.mentions[0].quote));
    }
    card.appendChild(body);
    card.tabIndex = 0;
    card.addEventListener('click', function () { openCandidateDrawer(cand.candidate_id); });
    card.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        openCandidateDrawer(cand.candidate_id);
      }
    });
    return card;
  }

  function renderProjects() {
    pGrid.textContent = '';
    var project = projectById(state.projectId);
    var all = project ? project.candidates : [];
    var showLow = pShowLow && pShowLow.checked;
    var candidates = all.filter(function (c) { return showLow || c.fit !== 'low'; });
    if (!all.length) {
      pGrid.appendChild(el('p', 'empty',
        'Пока нет кандидатов. Запустите sourcefolio registry-extract, затем registry-build.'));
      pResultCount.textContent = '0 кандидатов';
      return;
    }
    if (!candidates.length) {
      pGrid.appendChild(el('p', 'empty',
        'Все ' + all.length + ' кандидатов ниже порога — включите показ слабых.'));
    }
    ['high', 'medium', 'low'].forEach(function (fit) {
      var group = candidates.filter(function (c) { return c.fit === fit; });
      if (!group.length) { return; }
      var head = el('h3', 'cgroup', fitLabel(fit) + ' · ' + group.length);
      head.style.gridColumn = '1 / -1';
      pGrid.appendChild(head);
      group.forEach(function (cand) { pGrid.appendChild(buildCandidateCard(cand)); });
    });
    var hidden = all.length - candidates.length;
    pResultCount.textContent = 'Кандидатов: ' + candidates.length +
      (hidden ? ' (скрыто ' + hidden + ' low)' : '');
  }

  function switchView(view) {
    state.view = view === 'projects' ? 'projects' : 'archive';
    var archive = state.view === 'archive';
    viewArchive.hidden = !archive;
    viewProjects.hidden = archive;
    var buttons = viewSwitch.querySelectorAll('button');
    for (var i = 0; i < buttons.length; i++) {
      var pressed = buttons[i].getAttribute('data-view') === state.view;
      buttons[i].setAttribute('aria-pressed', pressed ? 'true' : 'false');
    }
    try { localStorage.setItem(VIEW_KEY, state.view); } catch (e) { }
    if (archive) { render(false); } else { renderProjects(); }
  }

  function matches(item, term, collection, kind, status, noteStatus, described) {
    if (collection && item.collections.indexOf(collection) === -1) { return false; }
    if (kind && item.kind !== kind) { return false; }
    if (status && item.status !== status) { return false; }
    if (described === 'described' && !item.described) { return false; }
    if (described === 'undescribed' && item.described) { return false; }
    var ann = annotation(item);
    if (noteStatus && ann.status !== noteStatus) { return false; }
    if (!term) { return true; }
    var hay = [item.display_title, item.title, item.snippet, item.description, item.author,
      item.external_id, item.collections.join(' '), item.hashtags.join(' '),
      item.summary, item.value, (item.topics || []).join(' '),
      ann.my_title, ann.why_saved, ann.note_preview]
      .filter(Boolean).join(' ').toLowerCase();
    return hay.indexOf(term) !== -1;
  }

  function filteredItems() {
    var term = q.value.trim().toLowerCase();
    return data.items.filter(function (it) {
      return matches(it, term, fCollection.value, fKind.value, fStatus.value,
        fNoteStatus.value, fDescribed.value);
    });
  }

  function render(reset) {
    if (reset) { state.shown = CHUNK; }
    var items = filteredItems();
    var grouped = fGroup.value !== '';
    var order = grouped ? groupOrder(items) : null;
    if (order) {
      items.sort(function (a, b) { return compareGrouped(order, a, b); });
    } else {
      items.sort(compare);
    }
    state.list = items;
    if (state.openId && !items.some(function (it) {
      return it.source_id === state.openId;
    })) {
      closeDrawer();
    }
    cards = {};
    grid.textContent = '';
    var slice = grouped ? items : items.slice(0, state.shown);
    var current = null;
    slice.forEach(function (it) {
      if (grouped) {
        var key = groupKey(it);
        if (key !== current) {
          current = key;
          var head = el('div', 'group-head');
          head.appendChild(el('span', null, groupLabel(key)));
          head.appendChild(el('span', 'n', String(order.counts[key])));
          grid.appendChild(head);
        }
      }
      grid.appendChild(buildCard(it));
    });
    if (!items.length) {
      var empty = el('div', 'empty');
      empty.style.gridColumn = '1 / -1';
      if (!data.items.length) {
        empty.appendChild(el('p', null, 'Архив пуст.'));
        empty.appendChild(el('p', null, '1. Загрузить коллекции:'));
        empty.appendChild(el('code', null, 'sourcefolio import-collections export.json'));
        empty.appendChild(el('p', null, '2. Описать элементы и проставить теги:'));
        empty.appendChild(el('code', null, 'sourcefolio item-note'));
        empty.appendChild(el('p', null, '3. Найти кандидатов для проектов:'));
        empty.appendChild(el('code', null, 'sourcefolio registry-extract'));
      } else {
        empty.appendChild(el('p', null, 'Ничего не найдено.'));
      }
      grid.appendChild(empty);
    }
    resultCount.textContent = 'Показано ' + slice.length + ' из ' + items.length;
    if (!grouped && items.length > state.shown) {
      showMore.hidden = false;
      showMore.textContent = 'Показать ещё (' + (items.length - state.shown) + ')';
    } else {
      showMore.hidden = true;
    }
    if (state.openId) { refreshDrawerHead(); }
  }

  function triageCounts() {
    var counts = { inbox: 0, keep: 0, drop: 0, done: 0, none: 0 };
    data.items.forEach(function (it) {
      var status = annotation(it).status;
      if (status && counts[status] != null) {
        counts[status] += 1;
      } else {
        counts.none += 1;
      }
    });
    return counts;
  }

  function buildTriage() {
    triageBar.textContent = '';
    var counts = triageCounts();
    var remaining = counts.none + counts.inbox;
    triageBar.appendChild(el('span', 'label', 'разбор:'));
    triageBar.appendChild(el('span', 'remaining', remaining + ' осталось'));
    ['inbox', 'keep', 'drop', 'done'].forEach(function (status) {
      var button = el('button', 'tstat ' + status);
      button.type = 'button';
      button.appendChild(el('span', 'sw'));
      button.appendChild(el('span', null, statusLabel(status)));
      button.appendChild(el('span', 'n', String(counts[status])));
      button.setAttribute('aria-pressed',
        fNoteStatus.value === status ? 'true' : 'false');
      button.addEventListener('click', function () {
        fNoteStatus.value = fNoteStatus.value === status ? '' : status;
        syncTriage();
        render(true);
      });
      triageBar.appendChild(button);
    });
    if (!CAN_WRITE) {
      triageBar.appendChild(el('span', 'triage-hint', 'запись — через sourcefolio serve'));
    }
  }

  function syncTriage() {
    var buttons = triageBar.querySelectorAll('.tstat');
    for (var i = 0; i < buttons.length; i++) {
      var name = buttons[i].className.replace('tstat ', '');
      buttons[i].setAttribute('aria-pressed', fNoteStatus.value === name ? 'true' : 'false');
    }
  }

  function refreshTriage() {
    var counts = triageCounts();
    var remaining = triageBar.querySelector('.remaining');
    if (remaining) {
      remaining.textContent = (counts.none + counts.inbox) + ' осталось';
    }
    var buttons = triageBar.querySelectorAll('.tstat');
    for (var i = 0; i < buttons.length; i++) {
      var name = buttons[i].className.replace('tstat ', '');
      var counter = buttons[i].querySelector('.n');
      if (counter && counts[name] != null) { counter.textContent = String(counts[name]); }
    }
  }

  function currentItem() {
    if (!state.openId) { return null; }
    for (var i = 0; i < state.list.length; i++) {
      if (state.list[i].source_id === state.openId) { return state.list[i]; }
    }
    return null;
  }

  function openDrawer(sourceId) {
    state.openId = sourceId;
    state.index = -1;
    state.candidateId = null;
    for (var i = 0; i < state.list.length; i++) {
      if (state.list[i].source_id === sourceId) { state.index = i; break; }
    }
    buildDrawer();
    drawer.hidden = false;
    backdrop.hidden = false;
    document.body.classList.add('drawer-open');
  }

  function closeDrawer() {
    state.openId = null;
    state.index = -1;
    state.candidateId = null;
    drawer.hidden = true;
    backdrop.hidden = true;
    drawer.textContent = '';
    document.body.classList.remove('drawer-open');
  }

  function openCandidateDrawer(candidateId) {
    state.openId = null;
    state.index = -1;
    state.candidateId = candidateId;
    buildCandidateDrawer();
    drawer.hidden = false;
    backdrop.hidden = false;
    document.body.classList.add('drawer-open');
  }

  function step(delta) {
    if (!state.openId || !state.list.length) { return; }
    if (state.index < 0) { return; }
    var next = state.index + delta;
    if (next < 0 || next >= state.list.length) { return; }
    openDrawer(state.list[next].source_id);
  }

  function refreshDrawerHead() {
    var count = drawer.querySelector('.drawer-count');
    if (!count) { return; }
    count.textContent = (state.index + 1) + ' / ' + state.list.length;
    var prev = drawer.querySelector('.nav.prev');
    var next = drawer.querySelector('.nav.next');
    if (prev) { prev.disabled = state.index <= 0; }
    if (next) { next.disabled = state.index >= state.list.length - 1; }
  }

  function buildDrawer() {
    var item = currentItem();
    drawer.textContent = '';
    if (!item) { closeDrawer(); return; }
    var ann = annotation(item);
    var head = el('div', 'drawer-head');
    var prev = el('button', 'nav prev');
    prev.type = 'button';
    prev.title = 'предыдущий';
    prev.appendChild(icon('left'));
    prev.addEventListener('click', function () { step(-1); });
    var next = el('button', 'nav next');
    next.type = 'button';
    next.title = 'следующий';
    next.appendChild(icon('right'));
    next.addEventListener('click', function () { step(1); });
    var close = el('button', 'nav close');
    close.type = 'button';
    close.title = 'закрыть';
    close.appendChild(icon('close'));
    close.addEventListener('click', closeDrawer);
    head.appendChild(prev);
    head.appendChild(next);
    head.appendChild(el('span', 'drawer-title', kindLabel(item.kind)));
    head.appendChild(el('span', 'drawer-count'));
    head.appendChild(close);
    drawer.appendChild(head);

    var body = el('div', 'drawer-body');
    var cover = el('div', 'dcover-wrap');
    if (item.thumb_uri) {
      var img = el('img', 'dcover');
      img.src = item.thumb_uri;
      img.alt = item.display_title;
      cover.appendChild(img);
    } else {
      var ph = el('div', 'dcover ph');
      ph.appendChild(el('span', 'ph-letter', item.marker));
      cover.appendChild(ph);
    }
    body.appendChild(cover);

    var info = el('section', 'dsec');
    info.appendChild(el('h2', 'dtitle', item.display_title));
    var meta = el('div', 'dmeta');
    if (item.author) { meta.appendChild(el('span', null, '@' + item.author)); }
    if (item.post_created_at) {
      meta.appendChild(el('span', null, fmtDate(item.post_created_at)));
    }
    if (item.stats.plays != null) {
      meta.appendChild(el('span', null, fmtInt(item.stats.plays) + ' просмотров'));
    }
    if (item.stats.likes != null) {
      meta.appendChild(el('span', null, fmtInt(item.stats.likes) + ' лайков'));
    }
    if (meta.childNodes.length) { info.appendChild(meta); }
    if (item.hashtags.length) {
      var tags = el('div', 'dtags');
      item.hashtags.forEach(function (t) {
        tags.appendChild(el('span', 'tag', '#' + t));
      });
      info.appendChild(tags);
    }
    if (item.canonical_url) {
      var actions = el('div', 'dactions');
      actions.style.marginTop = '10px';
      var open = el('a', 'btn primary');
      open.href = item.canonical_url;
      open.target = '_blank';
      open.rel = 'noopener';
      open.appendChild(icon('external'));
      open.appendChild(el('span', null, 'открыть в TikTok'));
      actions.appendChild(open);
      info.appendChild(actions);
    }
    body.appendChild(info);

    if (item.summary) {
      var know = el('section', 'dsec dknow');
      know.appendChild(el('h3', null, 'Суть'));
      know.appendChild(el('p', null, item.summary));
      if (item.item_kind || item.item_confidence) {
        know.appendChild(el('p', 'hint', 'тип: ' + (item.item_kind || '—') +
          ' · уверенность: ' + (item.item_confidence || '—')));
      }
      body.appendChild(know);
    }
    if (item.value || item.note_evidence) {
      var val = el('section', 'dsec block');
      val.appendChild(el('h3', null, 'Что взять'));
      if (item.value) { val.appendChild(el('p', null, item.value)); }
      if (item.note_evidence) {
        val.appendChild(el('p', 'dquote', '«' + item.note_evidence + '»'));
      }
      body.appendChild(val);
    }
    if (item.visuals && item.visuals.length) {
      var vsec = el('section', 'dsec block');
      vsec.appendChild(el('h3', null, 'Дизайн'));
      item.visuals.forEach(function (v) {
        var card = el('div', null);
        card.style.marginBottom = '10px';
        card.appendChild(el('p', 'hint', v.anchor + (v.grounded ? '' : ' · текст не подтверждён')));
        if (v.summary) { card.appendChild(el('p', null, v.summary)); }
        if (v.layout) { card.appendChild(el('p', null, v.layout)); }
        if (v.components && v.components.length) {
          var vchips = el('div', 'dtags');
          v.components.forEach(function (c) { vchips.appendChild(el('span', 'tag', c)); });
          card.appendChild(vchips);
        }
        if (v.palette && v.palette.length) {
          var vcolors = el('div', 'dtags');
          v.palette.forEach(function (c) { vcolors.appendChild(el('span', 'tag topic', c)); });
          card.appendChild(vcolors);
        }
        if (v.reusable && v.reusable.length) {
          var vrul = el('ul', 'limitations');
          v.reusable.forEach(function (r) { vrul.appendChild(el('li', null, r)); });
          card.appendChild(vrul);
        }
        (v.quotes || []).forEach(function (q) {
          card.appendChild(el('p', 'dquote', '«' + q + '»'));
        });
        vsec.appendChild(card);
      });
      body.appendChild(vsec);
    }
    var topics = item.topics || [];
    if (topics.length) {
      var tsec = el('section', 'dsec block');
      tsec.appendChild(el('h3', null, 'Теги'));
      var tchips = el('div', 'dtags');
      topics.forEach(function (t) { tchips.appendChild(el('span', 'tag topic', t)); });
      tsec.appendChild(tchips);
      body.appendChild(tsec);
    }
    if (item.entities && item.entities.length) {
      var esec = el('section', 'dsec block');
      esec.appendChild(el('h3', null, 'Сущности'));
      var echips = el('div', 'dtags');
      item.entities.forEach(function (name) {
        echips.appendChild(el('span', 'tag', name));
      });
      esec.appendChild(echips);
      body.appendChild(esec);
    }
    if (item.mechanics && item.mechanics.length) {
      var msec = el('section', 'dsec block');
      msec.appendChild(el('h3', null, 'Механика'));
      var mul = el('ul', 'limitations');
      item.mechanics.forEach(function (m) { mul.appendChild(el('li', null, m)); });
      msec.appendChild(mul);
      body.appendChild(msec);
    }
    if (item.facts && item.facts.length) {
      var fsec = el('section', 'dsec block');
      fsec.appendChild(el('h3', null, 'Факты'));
      var ful = el('ul', 'limitations');
      item.facts.forEach(function (f) { ful.appendChild(el('li', null, f)); });
      fsec.appendChild(ful);
      body.appendChild(fsec);
    }
    if (item.repositories && item.repositories.length) {
      var rsec = el('section', 'dsec block');
      rsec.appendChild(el('h3', null, 'Репозитории'));
      var rlist = el('div', 'dtags');
      item.repositories.forEach(function (url) {
        var a = el('a', 'tag topic', url.replace('https://', ''));
        a.href = url;
        a.target = '_blank';
        a.rel = 'noopener';
        rlist.appendChild(a);
      });
      rsec.appendChild(rlist);
      body.appendChild(rsec);
    }
    if (item.links && item.links.length) {
      var lsec = el('section', 'dsec block');
      lsec.appendChild(el('h3', null, 'Ссылки'));
      var llist = el('div', 'dtags');
      item.links.forEach(function (url) {
        var a = el('a', 'tag', url.replace('https://', ''));
        a.href = url;
        a.target = '_blank';
        a.rel = 'noopener';
        llist.appendChild(a);
      });
      lsec.appendChild(llist);
      body.appendChild(lsec);
    }
    if (item.needs_media) {
      var nm = el('section', 'dsec block');
      nm.appendChild(el('h3', null, 'Данные'));
      nm.appendChild(el('p', 'hint', 'Медиа не скачано: разбор построен только по текстам.'));
      body.appendChild(nm);
    }
    if (!item.described) {
      var noNote = el('section', 'dsec block');
      noNote.appendChild(el('h3', null, 'Нет описания'));
      noNote.appendChild(el('p', 'hint', 'Запустите команду описания, затем обновите страницу:'));
      noNote.appendChild(el('code', null, 'sourcefolio item-note'));
      body.appendChild(noNote);
    }
    var where = candidatesForSource(item.source_id);
    if (where.length) {
      var wsec = el('section', 'dsec block');
      wsec.appendChild(el('h3', null, 'Куда'));
      where.slice(0, 4).forEach(function (m) {
        wsec.appendChild(el('p', 'pwhy',
          m.project + ' · ' + fitLabel(m.mention.fit) + ' · ' + m.cand.title));
        wsec.appendChild(el('p', 'dquote', '«' + m.mention.quote + '»'));
      });
      body.appendChild(wsec);
    }

    body.appendChild(buildTriageSection(item));
    body.appendChild(buildNoteSection(item, ann));

    if (item.description) {
      var desc = el('section', 'dsec block');
      desc.appendChild(el('h3', null, 'Описание'));
      desc.appendChild(el('p', 'ddesc', item.description));
      body.appendChild(desc);
    }

    if (!item.thumb_uri) {
      var med = el('section', 'dsec block');
      med.appendChild(el('h3', null, 'Медиа'));
      med.appendChild(el(
        'p', 'hint', 'сохранены только метаданные — превью появится после загрузки'
      ));
      body.appendChild(med);
    } else if (item.media_state !== 'complete') {
      var med2 = el('section', 'dsec block');
      med2.appendChild(el('h3', null, 'Медиа'));
      med2.appendChild(el('p', 'hint', 'обложка сохранена, медиа не скачано'));
      body.appendChild(med2);
    }

    if (item.limitations.length) {
      var lim = el('section', 'dsec block');
      lim.appendChild(el('h3', null, 'Ограничения'));
      var ul = el('ul', 'limitations');
      item.limitations.forEach(function (t) { ul.appendChild(el('li', null, t)); });
      lim.appendChild(ul);
      body.appendChild(lim);
    }

    var prov = el('section', 'dsec block');
    prov.appendChild(el('h3', null, 'Провенанс'));
    var dl = el('dl', 'kv');
    addKV(dl, 'source_id', item.source_id);
    addKV(dl, 'capture_id', item.capture_id);
    if (item.title) { addKV(dl, 'title', item.title); }
    if (item.external_id) { addKV(dl, 'external_id', item.external_id); }
    if (item.canonical_url) { addLink(dl, 'canonical_url', item.canonical_url); }
    if (item.collections.length) { addKV(dl, 'collections', item.collections.join(', ')); }
    var collector = item.collector.actor_kind + ':' + item.collector.actor_id +
      ' · ' + item.collector.method;
    if (item.collector.version) { collector += ' · v' + item.collector.version; }
    addKV(dl, 'collector', collector);
    addKV(dl, 'захвачено', fmtDate(item.captured_at));
    prov.appendChild(dl);
    body.appendChild(prov);

    var art = el('section', 'dsec block');
    art.appendChild(el('h3', null, 'Артефакты (' + item.artifacts.length + ')'));
    var gridA = el('div', 'artifacts');
    item.artifacts.forEach(function (a) {
      var box = el('div', 'artifact');
      if (a.is_image) {
        var ai = el('img', 'art-media');
        ai.src = a.uri;
        ai.alt = a.role;
        ai.loading = 'lazy';
        box.appendChild(ai);
      } else if (a.is_video) {
        var v = el('video', 'art-media');
        v.src = a.uri;
        v.controls = true;
        v.preload = 'metadata';
        box.appendChild(v);
      }
      var metaBox = el('div', 'art-meta');
      metaBox.appendChild(el('span', 'art-role', a.role));
      metaBox.appendChild(el('span', 'art-sub', a.media_type + ' · ' + fmtSize(a.size_bytes)));
      var link = el('a', 'art-link', 'открыть');
      link.href = a.uri;
      link.target = '_blank';
      link.rel = 'noopener';
      metaBox.appendChild(link);
      box.appendChild(metaBox);
      gridA.appendChild(box);
    });
    art.appendChild(gridA);
    body.appendChild(art);

    if (item.derived.count) {
      var der = el('section', 'dsec block');
      der.appendChild(el('h3', null, 'Извлечённый текст (' + item.derived.count + ')'));
      item.derived.excerpts.forEach(function (ex) {
        var exBox = el('div', 'excerpt');
        var exHead = el('div', 'excerpt-head');
        exHead.appendChild(el('span', 'excerpt-kind', ex.kind));
        exHead.appendChild(el('span', 'excerpt-loc', ex.locator));
        exHead.appendChild(el('span', 'excerpt-ext', ex.extractor));
        exBox.appendChild(exHead);
        exBox.appendChild(el('p', 'excerpt-text', ex.text));
        der.appendChild(exBox);
      });
      body.appendChild(der);
    }

    drawer.appendChild(body);
    refreshDrawerHead();
  }

  function buildCandidateDrawer() {
    drawer.textContent = '';
    var cand = currentCandidate();
    if (!cand) { closeDrawer(); return; }
    var head = el('div', 'drawer-head');
    var close = el('button', 'nav close');
    close.type = 'button';
    close.title = 'закрыть';
    close.appendChild(icon('close'));
    close.addEventListener('click', closeDrawer);
    head.appendChild(el('span', 'drawer-title', 'кандидат'));
    head.appendChild(el('span', 'drawer-count'));
    head.appendChild(close);
    drawer.appendChild(head);

    var body = el('div', 'drawer-body');
    var info = el('section', 'dsec');
    info.appendChild(el('h2', 'dtitle', cand.title));
    var meta = el('div', 'dmeta');
    meta.appendChild(el('span', 'tag', candKindLabel(cand.kind)));
    meta.appendChild(el('span', 'pfit ' + cand.fit, 'фит: ' + fitLabel(cand.fit)));
    var badge = el('span', 'obadge ' + cand.status, candidateStatusLabel(cand.status));
    meta.appendChild(badge);
    if (cand.stale) {
      meta.appendChild(el('span', 'tag', 'устарел'));
    }
    info.appendChild(meta);
    if (cand.outcome) {
      info.appendChild(el('p', 'save-note', 'результат: ' + cand.outcome));
    }
    body.appendChild(info);

    var mentions = el('section', 'dsec block');
    mentions.appendChild(el('h3', null, 'Упоминания (' + cand.mentions.length + ')'));
    cand.mentions.forEach(function (mention) {
      var box = el('div', 'cmen');
      var quote = el('blockquote');
      quote.appendChild(el('p', null, mention.quote));
      box.appendChild(quote);
      var src = el('div', 'src');
      src.appendChild(el('span', null, mention.title || mention.url));
      var go = el('button', 'btn', 'к источнику');
      go.type = 'button';
      go.addEventListener('click', function () {
        switchView('archive');
        openDrawer(mention.source_id);
      });
      src.appendChild(go);
      box.appendChild(src);
      mentions.appendChild(box);
    });
    body.appendChild(mentions);

    var decision = el('section', 'dsec block');
    decision.appendChild(el('h3', null, 'Решение'));
    var row = el('div', 'triage-buttons');
    DECISIONS.forEach(function (choice) {
      var button = el('button', 'tbtn ' + choice.cls, choice.label);
      button.type = 'button';
      button.setAttribute('data-status', choice.status);
      button.setAttribute('aria-pressed', cand.status === choice.status ? 'true' : 'false');
      button.disabled = !CAN_WRITE;
      button.addEventListener('click', function () { applyDecision(cand, choice.status); });
      row.appendChild(button);
    });
    decision.appendChild(row);
    decision.appendChild(el('p', 'save-note'));

    var approverField = el('label', 'field');
    approverField.appendChild(el('span', null, 'принимает'));
    var approverInput = el('input');
    approverInput.type = 'text';
    approverInput.id = 'approver-input';
    approverInput.value = currentUser();
    approverInput.disabled = !CAN_WRITE;
    approverField.appendChild(approverInput);
    decision.appendChild(approverField);

    var rationaleField = el('label', 'field');
    rationaleField.appendChild(el('span', null, 'почему'));
    var rationaleInput = el('textarea');
    rationaleInput.id = 'rationale-input';
    rationaleInput.disabled = !CAN_WRITE;
    rationaleField.appendChild(rationaleInput);
    decision.appendChild(rationaleField);

    var outcomeField = el('label', 'field');
    outcomeField.appendChild(el('span', null, 'результат'));
    var outcomeInput = el('input');
    outcomeInput.type = 'text';
    outcomeInput.id = 'outcome-input';
    outcomeInput.value = cand.outcome || '';
    outcomeInput.disabled = !CAN_WRITE;
    outcomeField.appendChild(outcomeInput);
    decision.appendChild(outcomeField);

    body.appendChild(decision);

    drawer.appendChild(body);
  }

  function syncCandidateStatus(cand) {
    var badge = drawer.querySelector('.obadge');
    if (badge) {
      badge.className = 'obadge ' + cand.status;
      badge.textContent = candidateStatusLabel(cand.status);
    }
    var buttons = drawer.querySelectorAll('.tbtn');
    for (var i = 0; i < buttons.length; i++) {
      var status = buttons[i].getAttribute('data-status');
      buttons[i].setAttribute('aria-pressed', cand.status === status ? 'true' : 'false');
    }
  }

  function applyDecision(cand, status) {
    if (!CAN_WRITE || !cand) { return; }
    var note = drawer.querySelector('.save-note');
    var approverInput = drawer.querySelector('#approver-input');
    var rationaleInput = drawer.querySelector('#rationale-input');
    var outcomeInput = drawer.querySelector('#outcome-input');
    var approver = approverInput ? approverInput.value.trim() : '';
    if (status !== 'inbox' && !approver) {
      if (note) { note.className = 'save-note err'; note.textContent = 'нужен кто принимает'; }
      return;
    }
    var previous = cand.status;
    cand.status = status;
    syncCandidateStatus(cand);
    renderProjects();
    if (note) { note.className = 'save-note'; note.textContent = 'сохраняю…'; }
    var body = {
      candidate_id: cand.candidate_id,
      status: status,
      approved_by: status === 'inbox' ? null : approver,
      rationale: rationaleInput ? rationaleInput.value : ''
    };
    var outcome = outcomeInput ? outcomeInput.value.trim() : '';
    if (outcome) {
      body.outcome = outcome;
    } else if (cand.outcome) {
      body.outcome = '';
    }
    postCandidate(body, function () {
      if (approver) {
        try { localStorage.setItem(USER_KEY, approver); } catch (e) { }
      }
      cand.outcome = outcome || null;
      renderProjects();
      var fresh = drawer.querySelector('.save-note');
      if (fresh) { fresh.textContent = 'сохранено'; }
    }, function (message) {
      cand.status = previous;
      syncCandidateStatus(cand);
      renderProjects();
      var fresh = drawer.querySelector('.save-note');
      if (fresh) {
        fresh.className = 'save-note err';
        fresh.textContent = message;
      }
    });
  }

  function buildTriageSection(item) {
    var ann = annotation(item);
    var section = el('section', 'dsec block');
    section.appendChild(el('h3', null, 'Разбор'));
    var row = el('div', 'triage-buttons');
    ['keep', 'drop', 'done', 'inbox'].forEach(function (status) {
      var button = el('button', 'tbtn ' + status, statusLabel(status));
      button.type = 'button';
      button.setAttribute('aria-pressed', ann.status === status ? 'true' : 'false');
      button.disabled = !CAN_WRITE;
      button.addEventListener('click', function () { applyStatus(item, status); });
      row.appendChild(button);
    });
    section.appendChild(row);
    if (!CAN_WRITE) {
      section.appendChild(el(
        'p', 'hint', 'запись доступна через sourcefolio serve (см. README)'
      ));
    } else {
      section.appendChild(el(
        'p', 'hint', 'клавиши 1-4: оставить / не нужно / разобрано / инбокс'
      ));
    }
    return section;
  }

  function buildNoteSection(item, ann) {
    var section = el('section', 'dsec block');
    section.appendChild(el('h3', null, 'Моя подпись'));
    var titleField = el('label', 'field');
    titleField.appendChild(el('span', null, 'моё название'));
    var titleInput = el('input');
    titleInput.type = 'text';
    titleInput.value = ann.my_title || '';
    titleInput.disabled = !CAN_WRITE;
    titleField.appendChild(titleInput);
    section.appendChild(titleField);

    var whyField = el('label', 'field');
    whyField.appendChild(el('span', null, 'зачем сохранил'));
    var whyInput = el('textarea');
    whyInput.value = ann.why_saved || '';
    whyInput.disabled = !CAN_WRITE;
    whyField.appendChild(whyInput);
    section.appendChild(whyField);

    var row = el('div', 'save-row');
    var save = el('button', 'btn', 'Сохранить');
    save.type = 'button';
    save.disabled = !CAN_WRITE;
    var note = el('span', 'save-note');
    row.appendChild(save);
    row.appendChild(note);
    section.appendChild(row);

    save.addEventListener('click', function () {
      var body = { source_id: item.source_id };
      var clear = [];
      var nextTitle = titleInput.value.trim();
      var nextWhy = whyInput.value.trim();
      if (nextTitle) {
        body.my_title = nextTitle;
      } else if (ann.my_title) {
        clear.push('my_title');
      }
      if (nextWhy) {
        body.why_saved = nextWhy;
      } else if (ann.why_saved) {
        clear.push('why_saved');
      }
      if (clear.length) { body.clear = clear; }
      if (Object.keys(body).length === 1) {
        note.textContent = 'нечего сохранять';
        return;
      }
      save.disabled = true;
      note.className = 'save-note';
      note.textContent = 'сохраняю…';
      postNote(body, function (response) {
        ann.my_title = nextTitle || null;
        ann.why_saved = nextWhy || null;
        if (response && response.display_title) {
          item.display_title = response.display_title;
        }
        render(false);
        buildDrawer();
        var fresh = drawer.querySelector('.save-note');
        if (fresh) { fresh.textContent = 'сохранено'; }
      }, function (message) {
        note.className = 'save-note err';
        note.textContent = message;
        save.disabled = false;
      });
    });
    return section;
  }

  function applyStatus(item, status) {
    if (!CAN_WRITE) { return; }
    var ann = annotation(item);
    var previous = ann.status;
    ann.status = status;
    syncCardStatus(item);
    refreshTriage();
    syncDrawerStatus();
    postNote({ source_id: item.source_id, status: status }, function () {
      refreshTriage();
    }, function (message) {
      ann.status = previous;
      syncCardStatus(item);
      refreshTriage();
      syncDrawerStatus();
      var note = drawer.querySelector('.save-note');
      if (note) {
        note.className = 'save-note err';
        note.textContent = message;
      }
    });
  }

  function syncCardStatus(item) {
    var card = cards[item.source_id];
    if (card) { syncDot(item, card); }
  }

  function syncDrawerStatus() {
    var item = currentItem();
    if (!item) { return; }
    var ann = annotation(item);
    var buttons = drawer.querySelectorAll('.tbtn');
    for (var i = 0; i < buttons.length; i++) {
      var status = buttons[i].className.replace('tbtn ', '');
      buttons[i].setAttribute('aria-pressed', ann.status === status ? 'true' : 'false');
    }
  }

  function postJson(path, body, onOk, onError) {
    var xhr = new XMLHttpRequest();
    xhr.open('POST', path, true);
    xhr.setRequestHeader('Content-Type', 'application/json');
    xhr.setRequestHeader('X-Sourcefolio', '1');
    xhr.onload = function () {
      var payload = null;
      try { payload = JSON.parse(xhr.responseText); } catch (e) { payload = null; }
      if (xhr.status >= 200 && xhr.status < 300) {
        onOk(payload);
        return;
      }
      onError(payload && payload.error ? payload.error : 'ошибка ' + xhr.status);
    };
    xhr.onerror = function () { onError('сервер не отвечает'); };
    xhr.send(JSON.stringify(body));
  }

  function postNote(body, onOk, onError) {
    postJson('/api/note', body, onOk, onError);
  }

  function postCandidate(body, onOk, onError) {
    postJson('/api/candidate', body, onOk, onError);
  }

  var annotated = 0;
  data.items.forEach(function (it) {
    var a = annotation(it);
    if (a.my_title || a.why_saved || a.note_preview) { annotated++; }
  });
  var parts = [data.counts.sources + ' источников', data.collections.length + ' коллекций'];
  if (annotated) { parts.push(annotated + ' подписано'); }
  summary.textContent = parts.join(' · ');

  function setCollection(name) {
    fCollection.value = name;
    chipEls.forEach(function (c) {
      c.node.setAttribute('aria-pressed', c.name === name ? 'true' : 'false');
    });
    render(true);
  }

  function buildChips() {
    var all = document.createElement('button');
    all.type = 'button';
    all.className = 'chip';
    all.setAttribute('aria-pressed', 'true');
    all.appendChild(el('span', null, 'весь архив'));
    all.appendChild(el('span', 'n', String(data.counts.sources)));
    all.addEventListener('click', function () { setCollection(''); });
    chipbar.appendChild(all);
    chipEls.push({ name: '', node: all });
    data.collections.forEach(function (c) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'chip';
      b.setAttribute('aria-pressed', 'false');
      var dot = el('span', 'dot');
      dot.style.background = accentVar(c.name);
      b.appendChild(dot);
      b.appendChild(el('span', null, c.name));
      b.appendChild(el('span', 'n', String(c.count)));
      b.addEventListener('click', function () { setCollection(c.name); });
      chipbar.appendChild(b);
      chipEls.push({ name: c.name, node: b });
    });
  }

  function restoreSelect(select, key, fallback) {
    var stored = null;
    try { stored = localStorage.getItem(key); } catch (e) { stored = null; }
    if (stored) {
      for (var i = 0; i < select.options.length; i++) {
        if (select.options[i].value === stored) {
          select.value = stored;
          return;
        }
      }
    }
    select.value = fallback;
  }

  function persistSelect(select, key) {
    try { localStorage.setItem(key, select.value); } catch (e) { return; }
  }

  function buildProjectOptions() {
    var list = projectsList();
    var fallback = '';
    list.forEach(function (project) {
      var option = document.createElement('option');
      option.value = project.project_id;
      option.textContent = project.name + ' (' + project.candidates.length + ')';
      pProject.appendChild(option);
      if (!fallback && project.candidates.length) { fallback = project.project_id; }
    });
    if (!fallback && list.length) { fallback = list[0].project_id; }
    restoreSelect(pProject, PROJECT_KEY, fallback);
    state.projectId = pProject.value || fallback || null;
  }

  function storedView() {
    var stored = null;
    try { stored = localStorage.getItem(VIEW_KEY); } catch (e) { stored = null; }
    return stored === 'projects' ? 'projects' : 'archive';
  }

  data.collections.forEach(function (c) {
    var o = document.createElement('option');
    o.value = c.name;
    o.textContent = c.name + ' (' + c.count + ')';
    fCollection.appendChild(o);
  });
  var kinds = {};
  data.items.forEach(function (it) { kinds[it.kind] = true; });
  Object.keys(kinds).sort().forEach(function (k) {
    var o = document.createElement('option');
    o.value = k;
    o.textContent = kindLabel(k);
    fKind.appendChild(o);
  });

  restoreSelect(fSort, SORT_KEY, 'post-desc');
  restoreSelect(fGroup, GROUP_KEY, '');

  buildChips();
  buildTriage();
  buildProjectOptions();

  viewSwitch.addEventListener('click', function (e) {
    var button = e.target.closest('button[data-view]');
    if (!button) { return; }
    switchView(button.getAttribute('data-view'));
  });
  if (pShowLow) {
    pShowLow.addEventListener('change', function () { renderProjects(); });
  }
  pProject.addEventListener('change', function () {
    persistSelect(pProject, PROJECT_KEY);
    state.projectId = pProject.value;
    renderProjects();
  });

  q.addEventListener('input', function () { render(true); });
  fCollection.addEventListener('change', function () {
    chipEls.forEach(function (c) {
      c.node.setAttribute('aria-pressed', c.name === fCollection.value ? 'true' : 'false');
    });
    render(true);
  });
  fKind.addEventListener('change', function () { render(true); });
  fStatus.addEventListener('change', function () { render(true); });
  fNoteStatus.addEventListener('change', function () { syncTriage(); render(true); });
  fDescribed.addEventListener('change', function () { render(true); });
  fSort.addEventListener('change', function () {
    persistSelect(fSort, SORT_KEY);
    render(true);
  });
  fGroup.addEventListener('change', function () {
    persistSelect(fGroup, GROUP_KEY);
    render(true);
  });
  showMore.addEventListener('click', function () { state.shown += STEP; render(false); });
  backdrop.addEventListener('click', closeDrawer);

  document.addEventListener('keydown', function (e) {
    var tag = e.target && e.target.tagName ? e.target.tagName : '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') { return; }
    if (e.key === 'Escape') {
      if (state.openId || state.candidateId) { closeDrawer(); }
      return;
    }
    if (state.candidateId) {
      if (!CAN_WRITE) { return; }
      var decisions = { '1': 'accepted', '2': 'deferred', '3': 'rejected', '4': 'inbox' };
      if (decisions[e.key]) {
        e.preventDefault();
        applyDecision(currentCandidate(), decisions[e.key]);
      }
      return;
    }
    if (!state.openId) { return; }
    if (e.key === 'ArrowRight' || e.key === 'j') {
      e.preventDefault();
      step(1);
    } else if (e.key === 'ArrowLeft' || e.key === 'k') {
      e.preventDefault();
      step(-1);
    } else if (e.key === '1' || e.key === '2' || e.key === '3' || e.key === '4') {
      var item = currentItem();
      if (!item) { return; }
      var statuses = { '1': 'keep', '2': 'drop', '3': 'done', '4': 'inbox' };
      applyStatus(item, statuses[e.key]);
      step(1);
    }
  });

  switchView(storedView());
})();
</script>
</body>
</html>
"""
