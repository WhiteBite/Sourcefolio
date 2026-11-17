from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol
from urllib.parse import urlsplit

from pydantic import JsonValue

from sourcefolio.application.entity_extraction import find_repositories
from sourcefolio.application.extraction_ports import ExtractionRepository
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.llm_ports import ChatClient, LlmCacheStore
from sourcefolio.application.llm_text import extract_json_object
from sourcefolio.application.ports import SourcePacketRepository
from sourcefolio.application.registry_rank import rank_captures
from sourcefolio.application.saved_index import saved_comments, saved_index, saved_str
from sourcefolio.domain.extraction import LocatorKind
from sourcefolio.domain.source import ArtifactRole, CaptureId, SourceId, SourcePacket

SYSTEM_PROMPT = (
    "You describe one saved TikTok item for a personal knowledge base. "
    "Return ONLY one JSON object, no prose and no code fences, with this exact shape: "
    '{"summary": string, "value": string, "topics": [string], "kind": string, '
    '"confidence": "high"|"medium"|"low", "evidence": string, '
    '"entities": [string], "mechanics": [string], "facts": [string], '
    '"links": [string]}. '
    "summary is one or two sentences in the language of the item: what the item is about. "
    "value is what a developer could concretely take from it, or an empty string when "
    "the item carries no transferable content. "
    "topics are 1 to 6 broad reusable domains in lowercase kebab-case (a-z, 0-9, dash), "
    "for example agents, orchestration, llm, image-generation, video, design, marketing, "
    "finance, productivity, education, security, data. Never use product, company, person, "
    "repository or hashtag names as topics; put those in value instead. "
    "kind is one of: tool, library, technique, design-pattern, model, dataset, idea, news, "
    "entertainment. "
    "confidence is high when the provided text states the subject explicitly, medium when it "
    "is strongly implied, low when the text is mostly hashtags or promotion. "
    "evidence is a short verbatim quote copied from the provided text that supports the "
    "summary, or an empty string when the text has no usable quote. "
    "entities lists the concrete named things stated in the text: tools, libraries, models, "
    "repositories, products, services, commands. Copy names verbatim. "
    "mechanics lists how the thing works or what the approach is, one short sentence each. "
    "facts lists concrete numbers, limits, platforms or measurements stated in the text. "
    "links lists URLs that appear in the provided text, copied verbatim; never construct, "
    "complete or guess a URL. Repositories are usually github.com or gitlab.com links. "
    "Prefer text from OCR and transcripts over the caption; the OCR lines come from the "
    "screen, so commands and product names are often there. "
    "Never claim that the video lacks details. Judge only the provided text, and when it is "
    "thin say what the provided text is missing instead of what the video contains. "
    "Never invent tools, numbers or claims that are absent from the provided text."
)

GENERATOR_VERSION = "3"

BATCH_SYSTEM_PROMPT = (
    SYSTEM_PROMPT + " You are given several items separated by '=== ITEM <id> ===' markers. "
    "Return ONLY one JSON array with exactly one object per item, in the same order, "
    'and each object must carry "id" copied verbatim from its marker. '
    "Judge every item only from the text under its own marker."
)
_MAX_COMMENTS = 10
_MAX_TOPICS = 6
_MAX_SUMMARY_CHARS = 500
_MAX_VALUE_CHARS = 500
_MAX_EVIDENCE_CHARS = 300
_MAX_ENTITIES = 10
_MAX_MECHANICS = 8
_MAX_FACTS = 8
_MAX_LIST_CHARS = 240
_MAX_ATTEMPTS = 5
_DRY_RUN_PREVIEWS = 2
_TOPIC_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_LINK_PATTERN = re.compile(r"https?://[^\s<>\"')]+[^\s<>\"').,;:]")
_REPO_HOSTS = ("github.com", "gitlab.com", "bitbucket.org", "codeberg.org")
_MAX_LINKS = 10

ItemKind = Literal[
    "tool",
    "library",
    "technique",
    "design-pattern",
    "model",
    "dataset",
    "idea",
    "news",
    "entertainment",
]
ItemConfidence = Literal["high", "medium", "low"]

_KINDS: dict[str, ItemKind] = {
    "tool": "tool",
    "library": "library",
    "technique": "technique",
    "design-pattern": "design-pattern",
    "model": "model",
    "dataset": "dataset",
    "idea": "idea",
    "news": "news",
    "entertainment": "entertainment",
}
_CONFIDENCE: dict[str, ItemConfidence] = {
    "high": "high",
    "medium": "medium",
    "low": "low",
}


def _as_text(value: object, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


_TOPIC_ALIASES: dict[str, str] = {
    "artificial-intelligence": "ai",
    "artificialintelligence": "ai",
    "ai-tool": "ai-tools",
    "aitools": "ai-tools",
    "ai-tooling": "ai-tools",
    "agent": "agents",
    "ai-agent": "agents",
    "ai-agents": "agents",
    "llms": "llm",
    "language-model": "llm",
    "language-models": "llm",
    "model-context-protocol": "mcp",
    "chat-gpt": "chatgpt",
    "chatgpt4": "chatgpt",
    "gpt-4": "chatgpt",
    "gpt4": "chatgpt",
    "text-to-speech": "tts",
    "text-to-voice": "tts",
    "text-to-image": "image-generation",
    "image-gen": "image-generation",
    "text-to-video": "video-generation",
    "ui-ux": "ux",
    "ux-ui": "ux",
}


def normalize_topic(value: str) -> str:
    candidate = re.sub("[^a-z0-9]+", "-", value.strip().lower().lstrip("#")).strip("-")
    return _TOPIC_ALIASES.get(candidate, candidate)


def _as_topics(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    topics: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        candidate = normalize_topic(item)
        if not _TOPIC_PATTERN.fullmatch(candidate) or candidate in topics:
            continue
        topics.append(candidate)
        if len(topics) == _MAX_TOPICS:
            break
    return tuple(topics)


@dataclass(frozen=True)
class ItemNote:
    source_id: SourceId
    capture_id: CaptureId
    model: str
    prompt_fingerprint: str
    created_at: datetime
    summary: str
    value: str
    topics: tuple[str, ...]
    kind: ItemKind
    confidence: ItemConfidence
    evidence: str = ""
    limitations: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    mechanics: tuple[str, ...] = ()
    facts: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    repositories: tuple[str, ...] = ()
    needs_media: bool = False

    def to_payload(self) -> dict[str, JsonValue]:
        return {
            "schema_version": "item-note/v1",
            "source_id": self.source_id,
            "capture_id": self.capture_id,
            "model": self.model,
            "prompt_fingerprint": self.prompt_fingerprint,
            "created_at": self.created_at.isoformat(),
            "summary": self.summary,
            "value": self.value,
            "topics": list(self.topics),
            "kind": self.kind,
            "confidence": self.confidence,
            "evidence": self.evidence,
            "limitations": list(self.limitations),
            "entities": list(self.entities),
            "mechanics": list(self.mechanics),
            "facts": list(self.facts),
            "links": list(self.links),
            "repositories": list(self.repositories),
            "needs_media": self.needs_media,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, JsonValue]) -> ItemNote:
        created_at = payload.get("created_at")
        if not isinstance(created_at, str):
            raise ValueError("item note has no created_at")
        return cls(
            source_id=str(payload["source_id"]),
            capture_id=str(payload["capture_id"]),
            model=str(payload["model"]),
            prompt_fingerprint=str(payload["prompt_fingerprint"]),
            created_at=datetime.fromisoformat(created_at),
            summary=_as_text(payload.get("summary"), _MAX_SUMMARY_CHARS),
            value=_as_text(payload.get("value"), _MAX_VALUE_CHARS),
            topics=_as_topics(payload.get("topics")),
            kind=_parse_kind(payload.get("kind")),
            confidence=_parse_confidence(payload.get("confidence")),
            evidence=_as_text(payload.get("evidence"), _MAX_EVIDENCE_CHARS),
            limitations=_as_limitations(payload.get("limitations")),
            entities=_as_list(payload.get("entities"), _MAX_ENTITIES),
            mechanics=_as_list(payload.get("mechanics"), _MAX_MECHANICS),
            facts=_as_list(payload.get("facts"), _MAX_FACTS),
            links=_as_list(payload.get("links"), _MAX_LINKS),
            repositories=_as_list(payload.get("repositories"), _MAX_LINKS),
            needs_media=bool(payload.get("needs_media")),
        )

    @classmethod
    def from_text(
        cls,
        text: str,
        *,
        source_id: SourceId,
        capture_id: CaptureId,
        model: str,
        prompt_fingerprint: str,
        evidence_material: str,
        clock: Callable[[], datetime] | None = None,
        self_url: str | None = None,
        needs_media: bool = False,
        extra_limitations: tuple[str, ...] = (),
    ) -> ItemNote:
        payload = extract_json_object(text)
        summary = _as_text(payload.get("summary"), _MAX_SUMMARY_CHARS)
        if not summary:
            raise ValueError("item note has no summary")
        limitations: list[str] = list(extra_limitations)
        links = tuple(url for url in extract_links(evidence_material) if url != self_url)
        for candidate in _as_list(payload.get("links"), _MAX_LINKS):
            if candidate != self_url and candidate in evidence_material and candidate not in links:
                links = (*links, candidate)[:_MAX_LINKS]
        evidence = _as_text(payload.get("evidence"), _MAX_EVIDENCE_CHARS)
        if evidence and " ".join(evidence_material.split()).find(" ".join(evidence.split())) == -1:
            limitations.append("evidence quote not found in source text")
            evidence = ""
        return cls(
            source_id=source_id,
            capture_id=capture_id,
            model=model,
            prompt_fingerprint=prompt_fingerprint,
            created_at=(clock or (lambda: datetime.now(UTC)))(),
            summary=summary,
            value=_as_text(payload.get("value"), _MAX_VALUE_CHARS),
            topics=_as_topics(payload.get("topics")),
            kind=_parse_kind(payload.get("kind")),
            confidence=_parse_confidence(payload.get("confidence")),
            evidence=evidence,
            limitations=tuple(limitations),
            entities=_as_list(payload.get("entities"), _MAX_ENTITIES),
            mechanics=_as_list(payload.get("mechanics"), _MAX_MECHANICS),
            facts=_as_list(payload.get("facts"), _MAX_FACTS),
            links=links,
            repositories=tuple(
                dict.fromkeys(
                    (*find_repositories(evidence_material), *(u for u in links if _is_repo(u)))
                )
            )[:_MAX_LINKS],
            needs_media=needs_media,
        )


def _parse_kind(value: object) -> ItemKind:
    if not isinstance(value, str):
        raise ValueError("item note has no kind")
    candidate = value.strip().lower()
    kind = _KINDS.get(candidate)
    if kind is None:
        raise ValueError(f"unrecognised item kind: {candidate[:40]!r}")
    return kind


def _parse_confidence(value: object) -> ItemConfidence:
    if not isinstance(value, str):
        raise ValueError("item note has no confidence")
    candidate = value.strip().lower()
    confidence = _CONFIDENCE.get(candidate)
    if confidence is None:
        raise ValueError(f"unrecognised item confidence: {candidate[:40]!r}")
    return confidence


def _as_list(value: object, limit: int) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    items: list[str] = []
    for item in value:
        text = " ".join(item.split())[:_MAX_LIST_CHARS] if isinstance(item, str) else ""
        if text and text not in items:
            items.append(text)
        if len(items) == limit:
            break
    return tuple(items)


def _is_repo(url: str) -> bool:
    host = urlsplit(url).netloc.lower()
    if not any(host == name or host.endswith("." + name) for name in _REPO_HOSTS):
        return False
    return len([part for part in urlsplit(url).path.split("/") if part]) >= 2


def extract_links(text: str, limit: int = _MAX_LINKS) -> tuple[str, ...]:
    links: list[str] = []
    for match in _LINK_PATTERN.findall(text):
        candidate = match.rstrip(".,;:)")
        if candidate not in links:
            links.append(candidate)
        if len(links) == limit:
            break
    return tuple(links)


def _as_limitations(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str) and item.strip())


class ItemNoteStore(Protocol):
    def save(self, note: ItemNote) -> None: ...

    def for_capture(self, capture_id: CaptureId) -> ItemNote | None: ...

    def iter_all(self) -> tuple[ItemNote, ...]: ...


@dataclass(frozen=True)
class ItemNoteQuery:
    collections: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()
    limit: int | None = None
    refresh: bool = False
    dry_run: bool = False
    max_ocr_kb: int = 20
    concurrency: int = 1
    batch_size: int = 1

    def __post_init__(self) -> None:
        if self.limit is not None and self.limit < 1:
            raise ValueError("limit must be at least 1")
        if self.max_ocr_kb < 1:
            raise ValueError("max_ocr_kb must be at least 1")
        if self.concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        if self.batch_size < 1:
            raise ValueError("batch_size must be at least 1")


@dataclass(frozen=True)
class ItemNoteItemResult:
    source_id: SourceId
    capture_id: CaptureId
    status: Literal["processed", "skipped_cached", "failed"]
    error: str | None = None


@dataclass(frozen=True)
class _Processed:
    result: ItemNoteItemResult
    low_confidence: int = 0
    preview: tuple[str, str] | None = None


@dataclass(frozen=True)
class ItemNoteReport:
    collections: tuple[str, ...]
    model: str
    items_scanned: int
    processed: int
    skipped_cached: int
    failed: int
    low_confidence: int
    dry_run: bool
    previews: tuple[tuple[str, str], ...]
    results: tuple[ItemNoteItemResult, ...]


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")


def domain_topics(note: ItemNote) -> tuple[str, ...]:
    entity_slugs = {
        slug
        for entity in note.entities
        for slug in {_slug(entity), *(_slug(part) for part in re.split(r"[\/ ]+", entity))}
        if slug
    }
    return tuple(topic for topic in note.topics if topic not in entity_slugs)


def note_prompt_block(note: ItemNote) -> str:
    parts = [f"Summary: {note.summary}"]
    if note.value:
        parts.append(f"Value: {note.value}")
    if note.topics:
        parts.append(f"Topics: {', '.join(note.topics)}")
    parts.append(f"Kind: {note.kind} (confidence: {note.confidence})")
    return "\n".join(parts)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _ocr_text(
    extractions: ExtractionRepository | None,
    capture_id: CaptureId,
    max_ocr_kb: int,
) -> str:
    if extractions is None:
        return ""
    parts: list[str] = []
    for record in extractions.iter_for_capture(capture_id):
        text = record.text.strip()
        if text:
            parts.append(text)
    return _truncate_utf8("\n".join(parts), max_ocr_kb * 1024)


def build_item_prompt(packet: SourcePacket, ocr_text: str) -> str:
    saved = saved_index(packet)
    lines = [
        f"URL: {packet.source.canonical_url or 'unknown'}",
        f"Type: {packet.source.kind.value}",
        f"Author: {saved_str(saved, 'author') or 'unknown'}",
    ]
    title = packet.title or saved_str(saved, "desc")
    if title:
        lines.append(f"Title: {title}")
    lines.append(f"Description: {saved_str(saved, 'desc') or ''}")
    comments = saved_comments(saved)
    if comments:
        lines.append("Comments:")
        for comment in comments[:_MAX_COMMENTS]:
            text = saved_str(comment, "text")
            if text:
                lines.append(f"- {text}")
    if ocr_text:
        lines.append("OCR text:")
        lines.append(ocr_text)
    return "\n".join(lines)


def _batch_objects(text: str, source_ids: list[str]) -> dict[str, dict[str, object]]:
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end <= start:
        return {}
    try:
        parsed = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, list):
        return {}
    wanted = set(source_ids)
    objects: dict[str, dict[str, object]] = {}
    for item in parsed:
        if not isinstance(item, dict):
            continue
        identifier = item.get("id")
        if isinstance(identifier, str) and identifier in wanted and identifier not in objects:
            objects[identifier] = item
    return objects


def item_cache_key(packet: SourcePacket, user_prompt: str, *, model: str) -> str:
    material = f"{GENERATOR_VERSION}\x00{model}\x00{user_prompt}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return f"{packet.source_id}__{digest}"


def prompt_fingerprint(system_prompt: str, user_prompt: str, *, model: str) -> str:
    material = f"{GENERATOR_VERSION}\x00{model}\x00{system_prompt}\x00{user_prompt}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


class ItemNoteRunner:
    NAMESPACE = "item-notes"
    CACHE_NAMESPACE = "item-notes"

    def __init__(
        self,
        *,
        packets: SourcePacketRepository,
        client: ChatClient,
        cache: LlmCacheStore,
        notes: ItemNoteStore,
        model: str,
        extractions: ExtractionRepository | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
        retry_backoff_seconds: float = 0.5,
        progress: Callable[[int, int, str], None] | None = None,
    ) -> None:
        self._packets = packets
        self._client = client
        self._cache = cache
        self._notes = notes
        self._model = model
        self._extractions = extractions
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep or time.sleep
        self._retry_backoff = retry_backoff_seconds
        self._progress = progress

    def run(self, query: ItemNoteQuery) -> ItemNoteReport:
        selected = self._select(query)
        total = len(selected)
        if query.batch_size > 1 and not query.dry_run and total > 1:
            outcomes = self._run_batches(selected, query, total)
        elif query.concurrency == 1 or query.dry_run or total <= 1:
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
        results = [outcome.result for outcome in outcomes]
        previews = [outcome.preview for outcome in outcomes if outcome.preview is not None]
        return ItemNoteReport(
            collections=query.collections,
            model=self._model,
            items_scanned=total,
            processed=sum(item.status == "processed" for item in results),
            skipped_cached=sum(item.status == "skipped_cached" for item in results),
            failed=sum(item.status == "failed" for item in results),
            low_confidence=sum(outcome.low_confidence for outcome in outcomes),
            dry_run=query.dry_run,
            previews=tuple(previews[:_DRY_RUN_PREVIEWS]),
            results=tuple(results),
        )

    def _cache_model(self, batch_size: int) -> str:
        return self._model if batch_size == 1 else f"{self._model}#batch{batch_size}"

    def _run_batches(
        self,
        selected: list[SourcePacket],
        query: ItemNoteQuery,
        total: int,
    ) -> list[_Processed]:
        batches = [
            (position, selected[position - 1 : position - 1 + query.batch_size])
            for position in range(1, total + 1, query.batch_size)
        ]
        if query.concurrency == 1:
            grouped = [
                self._process_chunk(position, chunk, query, total) for position, chunk in batches
            ]
        else:
            with ThreadPoolExecutor(max_workers=query.concurrency) as pool:
                futures = [
                    pool.submit(self._process_chunk, position, chunk, query, total)
                    for position, chunk in batches
                ]
                grouped = [future.result() for future in futures]
        return [outcome for group in grouped for outcome in group]

    def _process_chunk(
        self,
        position: int,
        chunk: list[SourcePacket],
        query: ItemNoteQuery,
        total: int,
    ) -> list[_Processed]:
        cache_model = self._cache_model(query.batch_size)
        outcomes: dict[int, _Processed] = {}
        pending: list[tuple[int, SourcePacket, str, str, str]] = []
        for offset, packet in enumerate(chunk):
            ocr_text = _ocr_text(self._extractions, packet.capture_id, query.max_ocr_kb)
            user_prompt = build_item_prompt(packet, ocr_text)
            key = item_cache_key(packet, user_prompt, model=cache_model)
            fingerprint = prompt_fingerprint(SYSTEM_PROMPT, user_prompt, model=self._model)
            if not query.refresh:
                try:
                    cached = self._cache.load(key)
                except Exception:
                    cached = None
                note = self._cached_note(cached) if cached is not None else None
                if note is not None:
                    self._notes.save(note)
                    self._emit(position + offset, total, "skipped")
                    outcomes[offset] = _Processed(
                        result=self._result(packet, "skipped_cached"),
                        low_confidence=int(note.confidence == "low"),
                    )
                    continue
            pending.append((offset, packet, user_prompt, key, fingerprint))
        if pending:
            batched_prompt = "\n\n".join(
                f"=== ITEM {packet.source_id} ===\n{user_prompt}"
                for _, packet, user_prompt, _, _ in pending
            )
            answer, _error = self._complete(batched_prompt, system=BATCH_SYSTEM_PROMPT)
            objects = _batch_objects(
                answer or "", [packet.source_id for _, packet, _, _, _ in pending]
            )
            for offset, packet, user_prompt, key, fingerprint in pending:
                note = self._note_from_batch(
                    objects.get(packet.source_id),
                    packet=packet,
                    user_prompt=user_prompt,
                    fingerprint=fingerprint,
                )
                if note is None:
                    outcomes[offset] = self._process(position + offset, packet, query, total)
                    continue
                self._cache.save(key, note.to_payload())
                self._notes.save(note)
                self._emit(position + offset, total, "processed")
                outcomes[offset] = _Processed(
                    result=self._result(packet, "processed"),
                    low_confidence=int(note.confidence == "low"),
                )
        return [outcomes[offset] for offset in sorted(outcomes)]

    def _note_from_batch(
        self,
        candidate: object,
        *,
        packet: SourcePacket,
        user_prompt: str,
        fingerprint: str,
    ) -> ItemNote | None:
        if not isinstance(candidate, dict):
            return None
        try:
            needs_media, extra_limitations = self._media_flags(packet)
            return ItemNote.from_text(
                json.dumps(candidate, ensure_ascii=False),
                source_id=packet.source_id,
                capture_id=packet.capture_id,
                model=self._model,
                prompt_fingerprint=fingerprint,
                evidence_material=user_prompt,
                clock=self._clock,
                self_url=packet.source.canonical_url,
                needs_media=needs_media,
                extra_limitations=extra_limitations,
            )
        except ValueError:
            return None

    @staticmethod
    def _cached_note(payload: Mapping[str, JsonValue]) -> ItemNote | None:
        try:
            return ItemNote.from_payload(payload)
        except (KeyError, ValueError):
            return None

    def _process(
        self,
        position: int,
        packet: SourcePacket,
        query: ItemNoteQuery,
        total: int,
    ) -> _Processed:
        ocr_text = _ocr_text(self._extractions, packet.capture_id, query.max_ocr_kb)
        user_prompt = build_item_prompt(packet, ocr_text)
        key = item_cache_key(packet, user_prompt, model=self._model)
        fingerprint = prompt_fingerprint(SYSTEM_PROMPT, user_prompt, model=self._model)
        cached = None
        if not query.refresh:
            try:
                cached = self._cache.load(key)
            except Exception:
                cached = None
        if cached is not None:
            try:
                note = ItemNote.from_payload(cached)
            except (KeyError, ValueError):
                note = None
            if note is not None:
                if not query.dry_run:
                    self._notes.save(note)
                self._emit(position, total, "skipped")
                return _Processed(
                    result=self._result(packet, "skipped_cached"),
                    low_confidence=int(note.confidence == "low"),
                )
        if query.dry_run:
            self._emit(position, total, "processed")
            return _Processed(
                result=self._result(packet, "processed"),
                preview=(SYSTEM_PROMPT, user_prompt),
            )
        note_text, error = self._complete(user_prompt)
        if note_text is None:
            self._emit(position, total, "failed")
            return _Processed(result=self._result(packet, "failed", error=error))
        try:
            needs_media, extra_limitations = self._media_flags(packet)
            note = ItemNote.from_text(
                note_text,
                source_id=packet.source_id,
                capture_id=packet.capture_id,
                model=self._model,
                prompt_fingerprint=fingerprint,
                evidence_material=user_prompt,
                clock=self._clock,
                self_url=packet.source.canonical_url,
                needs_media=needs_media,
                extra_limitations=extra_limitations,
            )
        except ValueError as exc:
            self._emit(position, total, "failed")
            return _Processed(result=self._result(packet, "failed", error=str(exc)))
        self._cache.save(key, note.to_payload())
        self._notes.save(note)
        self._emit(position, total, "processed")
        return _Processed(
            result=self._result(packet, "processed"),
            low_confidence=int(note.confidence == "low"),
        )

    def _media_flags(self, packet: SourcePacket) -> tuple[bool, tuple[str, ...]]:
        has_video = any(
            artifact.role == ArtifactRole.ORIGINAL_VIDEO for artifact in packet.artifacts
        )
        if not has_video:
            return True, ("metadata only: video and audio were not transcribed",)
        if self._extractions is None:
            return True, ("media present but not transcribed",)
        has_timed_text = any(
            record.request.locator.kind == LocatorKind.TIMESTAMP
            for record in self._extractions.iter_for_capture(packet.capture_id)
        )
        if not has_timed_text:
            return True, ("media present but not transcribed",)
        return False, ()

    def _complete(
        self, user_prompt: str, *, system: str = SYSTEM_PROMPT
    ) -> tuple[str | None, str | None]:
        error: str | None = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                return self._client.complete(system, user_prompt), None
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                if attempt + 1 < _MAX_ATTEMPTS:
                    self._sleep(self._retry_backoff * (2**attempt))
        return None, error

    def _select(self, query: ItemNoteQuery) -> list[SourcePacket]:
        latest = latest_capture_per_source(self._packets.iter_packets())
        collections = {name.casefold() for name in query.collections}
        ranked = rank_captures(
            latest.values(),
            self._extractions,
            max_ocr_kb=query.max_ocr_kb,
        )
        order = {score.capture_id: position for position, score in enumerate(ranked)}
        wanted = set(query.source_ids)
        selected = [
            packet
            for packet in latest.values()
            if packet.capture_id in order
            and (not wanted or packet.source_id in wanted)
            and (
                not collections
                or collections & {collection.name.casefold() for collection in packet.collections}
            )
        ]
        selected.sort(key=lambda packet: order[packet.capture_id])
        if query.limit is not None:
            selected = selected[: query.limit]
        return selected

    def _emit(self, position: int, total: int, status: str) -> None:
        if self._progress is not None:
            self._progress(position, total, status)

    @staticmethod
    def _result(
        packet: SourcePacket,
        status: Literal["processed", "skipped_cached", "failed"],
        *,
        error: str | None = None,
    ) -> ItemNoteItemResult:
        return ItemNoteItemResult(
            source_id=packet.source_id,
            capture_id=packet.capture_id,
            status=status,
            error=error,
        )
