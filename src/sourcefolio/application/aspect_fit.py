from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import JsonValue

from sourcefolio.application.extraction_ports import ExtractionRepository
from sourcefolio.application.item_note import ItemNoteStore, note_prompt_block
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.llm_ports import ChatClient, LlmCacheStore
from sourcefolio.application.llm_text import (
    BATCH_PROMPT_SUFFIX,
    batch_marker,
    extract_json_object,
    extract_json_objects_by_id,
    item_prompt,
    ocr_prompt_text,
)
from sourcefolio.application.ports import SourcePacketRepository
from sourcefolio.domain.source import CaptureId, SourceId, SourcePacket


class AspectTag(StrEnum):
    UI_EFFECTS = "ui-effects"
    LLM_FEATURE = "llm-feature"
    DEV_TOOL = "dev-tool"
    PRODUCT_GROWTH = "product-growth"
    UX_DESIGN = "ux-design"
    SOCIAL_FEATURE = "social-feature"
    VIDEO_PRODUCTION = "video-production"
    MEDIA_REC = "media-rec"
    MEME = "meme"
    OTHER = "other"


ASPECT_TAGS = tuple(item.value for item in AspectTag)
CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1}

SYSTEM_PROMPT = (
    "You classify saved TikTok items into a controlled thematic aspect vocabulary. "
    "Return ONLY one JSON object, no prose and no code fences, with this exact shape: "
    '{"aspects": [{"tag": string, "confidence": "high"|"medium"|"low"}], '
    '"summary": string}. '
    "Choose from zero to three tags, only from this vocabulary: " + ", ".join(ASPECT_TAGS) + ". "
    "Use ui-effects for animations, transitions, visual interface effects and motion design. "
    "Use llm-feature for prompts, agents, RAG, fine-tuning, models and AI functionality. "
    "Use dev-tool for development tools, repositories, frameworks and CLI. "
    "Use product-growth for growth, monetization, marketing, metrics and virality. "
    "Use ux-design for UX techniques, design systems and interface patterns. "
    "Use social-feature for chats, matching, feeds, profiles, moderation and dating. "
    "Use video-production for editing, filming, storytelling and TikTok production. "
    "Use media-rec for film, series, book and game recommendations. "
    "Use meme for humor and entertainment. "
    "Use other only when nothing else fits. "
    "Write the summary in Russian. "
    "Never invent facts that are absent from the item metadata."
)

BATCH_SYSTEM_PROMPT = SYSTEM_PROMPT + BATCH_PROMPT_SUFFIX

_CONFIDENCES = frozenset({"high", "medium", "low"})
_MAX_ASPECTS = 3
_MAX_ATTEMPTS = 5
_DRY_RUN_PREVIEWS = 2
_INDEX_VERSION = 1
_GENERATOR_VERSION = "2"


def _as_str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


@dataclass(frozen=True)
class AspectAssignment:
    tag: str
    confidence: str

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> AspectAssignment | None:
        tag = _as_str(payload.get("tag")).casefold()
        if tag not in ASPECT_TAGS:
            return None
        confidence = _as_str(payload.get("confidence")).casefold()
        return cls(tag=tag, confidence=confidence if confidence in _CONFIDENCES else "low")

    def to_payload(self) -> dict[str, JsonValue]:
        return {"tag": self.tag, "confidence": self.confidence}


def _as_aspects(value: object) -> tuple[AspectAssignment, ...]:
    if not isinstance(value, list):
        return ()
    result: list[AspectAssignment] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        aspect = AspectAssignment.from_payload(item)
        if aspect is None or aspect.tag in seen:
            continue
        seen.add(aspect.tag)
        result.append(aspect)
        if len(result) == _MAX_ASPECTS:
            break
    return tuple(result)


@dataclass(frozen=True)
class AspectFitResult:
    aspects: tuple[AspectAssignment, ...]
    summary: str

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> AspectFitResult:
        return cls(
            aspects=_as_aspects(payload.get("aspects")),
            summary=_as_str(payload.get("summary")),
        )

    @classmethod
    def from_text(cls, text: str) -> AspectFitResult:
        return cls.from_payload(extract_json_object(text))

    def to_payload(self) -> dict[str, JsonValue]:
        return {
            "aspects": [aspect.to_payload() for aspect in self.aspects],
            "summary": self.summary,
        }


@dataclass(frozen=True)
class AspectFitIndexEntry:
    source_id: str
    capture_id: str
    url: str
    title: str
    aspects: tuple[AspectAssignment, ...]
    summary: str
    aspects_key: str
    updated_at: str

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> AspectFitIndexEntry:
        return cls(
            source_id=_as_str(payload.get("source_id")),
            capture_id=_as_str(payload.get("capture_id")),
            url=_as_str(payload.get("url")),
            title=_as_str(payload.get("title")),
            aspects=_as_aspects(payload.get("aspects")),
            summary=_as_str(payload.get("summary")),
            aspects_key=_as_str(payload.get("aspects_key")),
            updated_at=_as_str(payload.get("updated_at")),
        )

    def to_payload(self) -> dict[str, JsonValue]:
        return {
            "source_id": self.source_id,
            "capture_id": self.capture_id,
            "url": self.url,
            "title": self.title,
            "aspects": [aspect.to_payload() for aspect in self.aspects],
            "summary": self.summary,
            "aspects_key": self.aspects_key,
            "updated_at": self.updated_at,
        }

    def same_content(self, other: AspectFitIndexEntry) -> bool:
        return (
            self.source_id == other.source_id
            and self.capture_id == other.capture_id
            and self.url == other.url
            and self.title == other.title
            and self.aspects == other.aspects
            and self.summary == other.summary
            and self.aspects_key == other.aspects_key
        )


class AspectFitIndexStore(Protocol):
    def load(self) -> Mapping[str, JsonValue] | None:
        """Return the persisted aspect index, or None when absent or unreadable."""
        ...

    def save(self, payload: Mapping[str, JsonValue]) -> None:
        """Persist the aspect index, replacing any previous version."""
        ...


def parse_index(payload: Mapping[str, JsonValue] | None) -> dict[str, AspectFitIndexEntry]:
    if not isinstance(payload, Mapping):
        return {}
    items = payload.get("items")
    if not isinstance(items, dict):
        return {}
    entries: dict[str, AspectFitIndexEntry] = {}
    for value in items.values():
        if not isinstance(value, dict):
            continue
        entry = AspectFitIndexEntry.from_payload(value)
        if entry.source_id:
            entries[entry.source_id] = entry
    return entries


def _index_payload(entries: Mapping[str, AspectFitIndexEntry]) -> dict[str, JsonValue]:
    return {
        "version": _INDEX_VERSION,
        "aspects": list(ASPECT_TAGS),
        "items": {key: entries[key].to_payload() for key in sorted(entries)},
    }


@dataclass(frozen=True)
class AspectFitQuery:
    collections: tuple[str, ...] = ()
    concurrency: int = 1
    limit: int | None = None
    refresh: bool = False
    dry_run: bool = False
    max_ocr_kb: int = 20
    batch_size: int = 1

    def __post_init__(self) -> None:
        if any(not name.strip() for name in self.collections):
            raise ValueError("collection names must be non-empty")
        if self.limit is not None and self.limit < 1:
            raise ValueError("limit must be at least 1")
        if self.concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        if self.max_ocr_kb < 1:
            raise ValueError("max_ocr_kb must be at least 1")
        if self.batch_size < 1:
            raise ValueError("batch_size must be at least 1")


@dataclass(frozen=True)
class AspectFitItemResult:
    source_id: SourceId
    capture_id: CaptureId
    status: Literal["processed", "skipped_cached", "failed"]
    error: str | None = None


@dataclass(frozen=True)
class AspectFitReport:
    collections: tuple[str, ...]
    all_collections: bool
    model: str
    items_scanned: int
    processed: int
    skipped_cached: int
    failed: int
    untagged: int
    per_aspect: Mapping[str, int]
    dry_run: bool
    previews: tuple[tuple[str, str], ...]
    results: tuple[AspectFitItemResult, ...]


def _aspects_block() -> str:
    lines = ["Aspect vocabulary:"]
    lines.extend(f"- {tag}" for tag in ASPECT_TAGS)
    return "\n".join(lines)


def _build_user_prompt(
    packet: SourcePacket,
    ocr_text: str,
    note_text: str = "",
) -> str:
    return item_prompt(packet, ocr_text, note_text, _aspects_block())


def _cache_key(packet: SourcePacket, user_prompt: str, *, model: str) -> str:
    material = f"{_GENERATOR_VERSION}\x00{model}\x00{user_prompt}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return f"{packet.source_id}__{digest}"


def aspects_key() -> str:
    encoded = json.dumps(list(ASPECT_TAGS), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


class AspectFitRunner:
    CACHE_NAMESPACE = "aspect-fit"

    def __init__(
        self,
        *,
        packets: SourcePacketRepository,
        client: ChatClient,
        cache: LlmCacheStore,
        index: AspectFitIndexStore,
        model: str,
        extractions: ExtractionRepository | None = None,
        notes: ItemNoteStore | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
        retry_backoff_seconds: float = 0.5,
        progress: Callable[[int, int, str], None] | None = None,
    ) -> None:
        self._packets = packets
        self._client = client
        self._cache = cache
        self._index = index
        self._model = model
        self._aspects_key = aspects_key()
        self._extractions = extractions
        self._notes = notes
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep or time.sleep
        self._retry_backoff = retry_backoff_seconds
        self._progress = progress

    def run(self, query: AspectFitQuery) -> AspectFitReport:
        selected = self._select(query)
        existing = self._load_index()
        entries = dict(existing)
        results: list[AspectFitItemResult] = []
        previews: list[tuple[str, str]] = []
        total = len(selected)
        cache_model = self._cache_model(query.batch_size)

        def prompt_for(packet: SourcePacket) -> str:
            ocr_text = ocr_prompt_text(self._extractions, packet.capture_id, query.max_ocr_kb)
            return _build_user_prompt(packet, ocr_text, self._note_text(packet.capture_id))

        def work(
            packet: SourcePacket,
        ) -> tuple[SourcePacket, str, AspectFitResult | None, str | None]:
            user_prompt = prompt_for(packet)
            key = _cache_key(packet, user_prompt, model=cache_model)
            if not query.refresh:
                try:
                    cached = self._cache.load(key)
                except Exception:
                    cached = None
                if cached is not None:
                    return packet, "skipped_cached", AspectFitResult.from_payload(cached), None
            if query.dry_run:
                return packet, "preview", None, user_prompt
            fit, error = self._complete(user_prompt)
            if fit is None:
                return packet, "failed", None, error
            self._cache.save(key, fit.to_payload())
            return packet, "processed", fit, None

        def work_batch(
            chunk: list[SourcePacket],
        ) -> list[tuple[SourcePacket, str, AspectFitResult | None, str | None]]:
            prompts = {packet.source_id: prompt_for(packet) for packet in chunk}
            keys = {
                packet.source_id: _cache_key(packet, prompts[packet.source_id], model=cache_model)
                for packet in chunk
            }
            resolved: dict[str, tuple[SourcePacket, str, AspectFitResult | None, str | None]] = {}
            pending: list[SourcePacket] = []
            for packet in chunk:
                if not query.refresh:
                    try:
                        cached = self._cache.load(keys[packet.source_id])
                    except Exception:
                        cached = None
                    if cached is not None:
                        resolved[packet.source_id] = (
                            packet,
                            "skipped_cached",
                            AspectFitResult.from_payload(cached),
                            None,
                        )
                        continue
                pending.append(packet)
            if pending:
                batched = "\n\n".join(
                    f"{batch_marker(packet.source_id)}\n{prompts[packet.source_id]}"
                    for packet in pending
                )
                text, _error = self._complete_text(batched, system=BATCH_SYSTEM_PROMPT)
                objects = extract_json_objects_by_id(
                    text or "", [packet.source_id for packet in pending]
                )
                for packet in pending:
                    payload = objects.get(packet.source_id)
                    if payload is None or "aspects" not in payload:
                        resolved[packet.source_id] = work(packet)
                        continue
                    fit = AspectFitResult.from_payload(payload)
                    self._cache.save(keys[packet.source_id], fit.to_payload())
                    resolved[packet.source_id] = (packet, "processed", fit, None)
            return [resolved[packet.source_id] for packet in chunk]

        if query.batch_size > 1 and not query.dry_run and len(selected) > 1:
            chunks = [
                selected[index : index + query.batch_size]
                for index in range(0, len(selected), query.batch_size)
            ]
            if query.concurrency == 1 or len(chunks) <= 1:
                groups = [work_batch(chunk) for chunk in chunks]
            else:
                with ThreadPoolExecutor(max_workers=query.concurrency) as pool:
                    futures = [pool.submit(work_batch, chunk) for chunk in chunks]
                    groups = [future.result() for future in futures]
            outcomes = [outcome for group in groups for outcome in group]
        elif query.concurrency == 1 or query.dry_run or len(selected) <= 1:
            outcomes = [work(packet) for packet in selected]
        else:
            with ThreadPoolExecutor(max_workers=query.concurrency) as pool:
                single_futures = [pool.submit(work, packet) for packet in selected]
                outcomes = [future.result() for future in single_futures]
        for position, (packet, status, fit, detail) in enumerate(outcomes, start=1):
            if status == "skipped_cached" and fit is not None:
                entries[packet.source_id] = self._entry(packet, fit, existing.get(packet.source_id))
                results.append(self._result(packet, "skipped_cached"))
                self._emit_progress(position, total, "skipped")
            elif status == "preview":
                if detail is not None and len(previews) < _DRY_RUN_PREVIEWS:
                    previews.append((SYSTEM_PROMPT, detail))
                results.append(self._result(packet, "processed"))
                self._emit_progress(position, total, "processed")
            elif status == "failed":
                results.append(self._result(packet, "failed", error=detail))
                self._emit_progress(position, total, "failed")
            elif fit is not None:
                entries[packet.source_id] = self._entry(packet, fit, existing.get(packet.source_id))
                results.append(self._result(packet, "processed"))
                self._emit_progress(position, total, "processed")

        if not query.dry_run:
            self._index.save(_index_payload(entries))

        per_aspect, untagged = self._aggregate(entries)
        return AspectFitReport(
            collections=query.collections,
            all_collections=not query.collections,
            model=self._model,
            items_scanned=len(selected),
            processed=sum(item.status == "processed" for item in results),
            skipped_cached=sum(item.status == "skipped_cached" for item in results),
            failed=sum(item.status == "failed" for item in results),
            untagged=untagged,
            per_aspect=per_aspect,
            dry_run=query.dry_run,
            previews=tuple(previews),
            results=tuple(results),
        )

    def _note_text(self, capture_id: CaptureId) -> str:
        if self._notes is None:
            return ""
        note = self._notes.for_capture(capture_id)
        if note is None:
            return ""
        return note_prompt_block(note)

    def _cache_model(self, batch_size: int) -> str:
        return self._model if batch_size == 1 else f"{self._model}#batch{batch_size}"

    def _complete_text(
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

    def _complete(self, user_prompt: str) -> tuple[AspectFitResult | None, str | None]:
        error: str | None = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                text = self._client.complete(SYSTEM_PROMPT, user_prompt)
                return AspectFitResult.from_text(text), None
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                if attempt + 1 < _MAX_ATTEMPTS:
                    self._sleep(self._retry_backoff * (2**attempt))
        return None, error

    def _entry(
        self,
        packet: SourcePacket,
        result: AspectFitResult,
        previous: AspectFitIndexEntry | None,
    ) -> AspectFitIndexEntry:
        entry = AspectFitIndexEntry(
            source_id=packet.source_id,
            capture_id=packet.capture_id,
            url=packet.source.canonical_url or "",
            title=packet.title or packet.source.external_id or "",
            aspects=result.aspects,
            summary=result.summary,
            aspects_key=self._aspects_key,
            updated_at=self._clock().isoformat(),
        )
        if previous is not None and previous.same_content(entry):
            return previous
        return entry

    def _aggregate(
        self,
        entries: Mapping[str, AspectFitIndexEntry],
    ) -> tuple[dict[str, int], int]:
        per_aspect = {tag: 0 for tag in ASPECT_TAGS}
        untagged = 0
        for entry in entries.values():
            if not entry.aspects:
                untagged += 1
                continue
            for aspect in entry.aspects:
                per_aspect[aspect.tag] += 1
        return per_aspect, untagged

    def _load_index(self) -> dict[str, AspectFitIndexEntry]:
        try:
            payload = self._index.load()
        except Exception:
            return {}
        return parse_index(payload)

    def _emit_progress(self, position: int, total: int, status: str) -> None:
        if self._progress is not None:
            self._progress(position, total, status)

    def _select(self, query: AspectFitQuery) -> list[SourcePacket]:
        latest = latest_capture_per_source(self._packets.iter_packets())
        if query.collections:
            wanted = {name.casefold() for name in query.collections}
            selected = [
                packet
                for packet in latest.values()
                if wanted & {item.name.casefold() for item in packet.collections}
            ]
        else:
            selected = list(latest.values())
        selected.sort(key=lambda packet: (-packet.captured_at.timestamp(), packet.capture_id))
        if query.limit is not None:
            selected = selected[: query.limit]
        return selected

    @staticmethod
    def _result(
        packet: SourcePacket,
        status: Literal["processed", "skipped_cached", "failed"],
        *,
        error: str | None = None,
    ) -> AspectFitItemResult:
        return AspectFitItemResult(
            source_id=packet.source_id,
            capture_id=packet.capture_id,
            status=status,
            error=error,
        )
