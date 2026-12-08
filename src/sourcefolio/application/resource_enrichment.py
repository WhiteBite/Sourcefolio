from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from pydantic import JsonValue

from sourcefolio.application.llm_ports import ChatClient, LlmCacheStore
from sourcefolio.application.llm_text import (
    BATCH_PROMPT_SUFFIX,
    batch_marker,
    extract_json_object,
    extract_json_objects_by_id,
)
from sourcefolio.domain.registry import Candidate, CandidateKind, RegistryRoute, RegistrySnapshot

RESOURCE_KINDS: tuple[str, ...] = (
    CandidateKind.TOOL.value,
    CandidateKind.REPOSITORY.value,
    CandidateKind.SERVICE.value,
    CandidateKind.MODEL.value,
    CandidateKind.LIBRARY.value,
    CandidateKind.DATASET.value,
)

SYSTEM_PROMPT = (
    "You enrich mentions of developer resources (tools, repositories, services, models, "
    "libraries, datasets) extracted from saved TikTok videos. "
    "Return ONLY one JSON object, no prose and no code fences, with this exact shape: "
    '{"name": string, "url": string|null, "one_liner": string, '
    '"confidence": "high"|"medium"|"low"|"unknown"}. '
    '"name" is the canonical display name of the resource. '
    '"one_liner" is a single line in Russian saying what the resource is. '
    '"url" is the canonical URL (the official site or the github.com/org/repository page) '
    "but ONLY when this is a widely known project or product with an obvious canonical address. "
    "If you are not certain of the exact canonical URL, return null. "
    "NEVER invent or guess a URL. "
    "When the url is null the confidence must not be higher than medium. "
    'Use confidence "unknown" when the evidence is insufficient to identify the resource. '
    "Never invent facts that are absent from the item data."
)

BATCH_SYSTEM_PROMPT = SYSTEM_PROMPT + BATCH_PROMPT_SUFFIX

_OutcomeStatus = Literal["processed", "skipped_cached", "failed", "preview"]
_Outcome = tuple["Candidate", _OutcomeStatus, "ResourceEnrichment | None", "str | None"]

_CONFIDENCES = frozenset({"high", "medium", "low", "unknown"})
_MAX_ATTEMPTS = 5
_MAX_QUOTES = 3
_QUOTE_CHARS = 200
_DRY_RUN_PREVIEWS = 2
_INDEX_VERSION = 1
_GENERATOR_VERSION = "1"


def _as_str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url.startswith(("https://", "http://")):
        return None
    if any(character.isspace() for character in url):
        return None
    return url


@dataclass(frozen=True)
class ResourceEnrichment:
    name: str
    url: str | None
    one_liner: str
    confidence: str

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> ResourceEnrichment:
        confidence = _as_str(payload.get("confidence")).casefold()
        if confidence not in _CONFIDENCES:
            confidence = "unknown"
        url = _clean_url(payload.get("url"))
        if confidence in ("low", "unknown"):
            url = None
        return cls(
            name=_as_str(payload.get("name")),
            url=url,
            one_liner=_as_str(payload.get("one_liner")),
            confidence=confidence,
        )

    def to_payload(self) -> dict[str, JsonValue]:
        return {
            "name": self.name,
            "url": self.url,
            "one_liner": self.one_liner,
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class ResourceEnrichmentIndexEntry:
    key: str
    kind: str
    project_id: str
    name: str
    url: str | None
    one_liner: str
    confidence: str
    updated_at: str

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> ResourceEnrichmentIndexEntry:
        confidence = _as_str(payload.get("confidence")).casefold()
        return cls(
            key=_as_str(payload.get("key")),
            kind=_as_str(payload.get("kind")),
            project_id=_as_str(payload.get("project_id")),
            name=_as_str(payload.get("name")),
            url=_clean_url(payload.get("url")),
            one_liner=_as_str(payload.get("one_liner")),
            confidence=confidence if confidence in _CONFIDENCES else "unknown",
            updated_at=_as_str(payload.get("updated_at")),
        )

    def to_payload(self) -> dict[str, JsonValue]:
        return {
            "key": self.key,
            "kind": self.kind,
            "project_id": self.project_id,
            "name": self.name,
            "url": self.url,
            "one_liner": self.one_liner,
            "confidence": self.confidence,
            "updated_at": self.updated_at,
        }


class ResourceEnrichmentIndexStore(Protocol):
    def load(self) -> Mapping[str, JsonValue] | None:
        """Return the persisted enrichment index, or None when absent or unreadable."""
        ...

    def save(self, payload: Mapping[str, JsonValue]) -> None:
        """Persist the enrichment index, replacing any previous version."""
        ...


class RegistrySnapshotProvider(Protocol):
    def load_latest(self) -> RegistrySnapshot | None:
        """Return the latest registry snapshot, or None when absent."""
        ...


class RegistryRouteProvider(Protocol):
    def iter_all(self) -> Iterator[RegistryRoute]:
        """Iterate over all persisted registry routes."""
        ...


def parse_index(payload: Mapping[str, JsonValue] | None) -> dict[str, ResourceEnrichmentIndexEntry]:
    if not isinstance(payload, Mapping):
        return {}
    items = payload.get("items")
    if not isinstance(items, dict):
        return {}
    entries: dict[str, ResourceEnrichmentIndexEntry] = {}
    for value in items.values():
        if not isinstance(value, dict):
            continue
        entry = ResourceEnrichmentIndexEntry.from_payload(value)
        if entry.key:
            entries[entry.key] = entry
    return entries


def _index_payload(entries: Mapping[str, ResourceEnrichmentIndexEntry]) -> dict[str, JsonValue]:
    return {
        "version": _INDEX_VERSION,
        "items": {key: entries[key].to_payload() for key in sorted(entries)},
    }


def _safe_key_fragment(key: str) -> str:
    fragment = "".join(
        character if character.isalnum() or character in "-._" else "_" for character in key
    )
    return fragment[:48] or "resource"


def _cache_key(key: str, user_prompt: str, *, model: str) -> str:
    material = f"{_GENERATOR_VERSION}\x00{model}\x00{user_prompt}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return f"{_safe_key_fragment(key)}__{digest}"


def _build_user_prompt(candidate: Candidate, quotes: tuple[str, ...]) -> str:
    lines = [
        f"Key: {candidate.key}",
        f"Kind: {candidate.kind.value}",
        f"Title: {candidate.title}",
    ]
    if candidate.aliases:
        lines.append("Aliases: " + ", ".join(candidate.aliases))
    if quotes:
        lines.append("Evidence quotes:")
        for quote in quotes:
            lines.append(f'- "{quote}"')
    return "\n".join(lines)


@dataclass(frozen=True)
class ResourceEnrichmentQuery:
    limit: int | None = None
    refresh: bool = False
    dry_run: bool = False
    concurrency: int = 1
    batch_size: int = 8

    def __post_init__(self) -> None:
        if self.limit is not None and self.limit < 1:
            raise ValueError("limit must be at least 1")
        if self.concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        if self.batch_size < 1:
            raise ValueError("batch_size must be at least 1")


@dataclass(frozen=True)
class ResourceEnrichmentItemResult:
    key: str
    status: Literal["processed", "skipped_cached", "failed"]
    error: str | None = None


@dataclass(frozen=True)
class ResourceEnrichmentReport:
    model: str
    snapshot_id: str | None
    items_scanned: int
    processed: int
    skipped_cached: int
    failed: int
    per_kind: Mapping[str, int]
    dry_run: bool
    previews: tuple[tuple[str, str], ...]
    results: tuple[ResourceEnrichmentItemResult, ...]


class ResourceEnrichmentRunner:
    CACHE_NAMESPACE = "resource-enrichment"

    def __init__(
        self,
        *,
        snapshots: RegistrySnapshotProvider,
        routes: RegistryRouteProvider | None,
        client: ChatClient,
        cache: LlmCacheStore,
        index: ResourceEnrichmentIndexStore,
        model: str,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
        retry_backoff_seconds: float = 0.5,
        progress: Callable[[int, int, str], None] | None = None,
    ) -> None:
        self._snapshots = snapshots
        self._routes = routes
        self._client = client
        self._cache = cache
        self._index = index
        self._model = model
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep or time.sleep
        self._retry_backoff = retry_backoff_seconds
        self._progress = progress

    def run(self, query: ResourceEnrichmentQuery) -> ResourceEnrichmentReport:
        snapshot = self._snapshots.load_latest()
        candidates = self._select(snapshot, query)
        quotes = self._collect_quotes(candidates)
        entries = self._load_index()
        results: list[ResourceEnrichmentItemResult] = []
        previews: list[tuple[str, str]] = []
        total = len(candidates)

        def prompt_for(candidate: Candidate) -> str:
            return _build_user_prompt(candidate, quotes.get(candidate.key, ()))

        def work(candidate: Candidate) -> _Outcome:
            user_prompt = prompt_for(candidate)
            key = _cache_key(candidate.key, user_prompt, model=self._model)
            if not query.refresh:
                try:
                    cached = self._cache.load(key)
                except Exception:
                    cached = None
                if cached is not None:
                    return (
                        candidate,
                        "skipped_cached",
                        ResourceEnrichment.from_payload(cached),
                        None,
                    )
            if query.dry_run:
                return candidate, "preview", None, user_prompt
            fit, error = self._complete(user_prompt)
            if fit is None:
                return candidate, "failed", None, error
            self._cache.save(key, fit.to_payload())
            return candidate, "processed", fit, None

        def work_batch(chunk: list[Candidate]) -> list[_Outcome]:
            prompts = {candidate.candidate_id: prompt_for(candidate) for candidate in chunk}
            keys = {
                candidate.candidate_id: _cache_key(
                    candidate.key, prompts[candidate.candidate_id], model=self._model
                )
                for candidate in chunk
            }
            resolved: dict[str, _Outcome] = {}
            pending: list[Candidate] = []
            for candidate in chunk:
                if not query.refresh:
                    try:
                        cached = self._cache.load(keys[candidate.candidate_id])
                    except Exception:
                        cached = None
                    if cached is not None:
                        resolved[candidate.candidate_id] = (
                            candidate,
                            "skipped_cached",
                            ResourceEnrichment.from_payload(cached),
                            None,
                        )
                        continue
                pending.append(candidate)
            if pending:
                batched = "\n\n".join(
                    f"{batch_marker(candidate.candidate_id)}\n{prompts[candidate.candidate_id]}"
                    for candidate in pending
                )
                text = self._complete_text(batched, system=BATCH_SYSTEM_PROMPT)
                objects = extract_json_objects_by_id(
                    text or "", [candidate.candidate_id for candidate in pending]
                )
                for candidate in pending:
                    payload = objects.get(candidate.candidate_id)
                    if payload is None or "one_liner" not in payload:
                        resolved[candidate.candidate_id] = work(candidate)
                        continue
                    fit = ResourceEnrichment.from_payload(payload)
                    self._cache.save(keys[candidate.candidate_id], fit.to_payload())
                    resolved[candidate.candidate_id] = (candidate, "processed", fit, None)
            return [resolved[candidate.candidate_id] for candidate in chunk]

        if query.batch_size > 1 and not query.dry_run and len(candidates) > 1:
            chunks = [
                candidates[position : position + query.batch_size]
                for position in range(0, len(candidates), query.batch_size)
            ]
            if query.concurrency == 1 or len(chunks) <= 1:
                groups = [work_batch(chunk) for chunk in chunks]
            else:
                with ThreadPoolExecutor(max_workers=query.concurrency) as pool:
                    futures = [pool.submit(work_batch, chunk) for chunk in chunks]
                    groups = [future.result() for future in futures]
            outcomes = [outcome for group in groups for outcome in group]
        else:
            outcomes = [work(candidate) for candidate in candidates]

        for position, (candidate, status, fit, detail) in enumerate(outcomes, start=1):
            if (status == "skipped_cached" or status == "processed") and fit is not None:
                entries[candidate.key] = self._entry(candidate, fit)
                results.append(ResourceEnrichmentItemResult(key=candidate.key, status=status))
                self._emit_progress(position, total, status)
            elif status == "preview":
                if detail is not None and len(previews) < _DRY_RUN_PREVIEWS:
                    previews.append((SYSTEM_PROMPT, detail))
                results.append(ResourceEnrichmentItemResult(key=candidate.key, status="processed"))
                self._emit_progress(position, total, "processed")
            elif status == "failed":
                results.append(
                    ResourceEnrichmentItemResult(key=candidate.key, status="failed", error=detail)
                )
                self._emit_progress(position, total, "failed")

        if not query.dry_run:
            self._index.save(_index_payload(entries))

        return ResourceEnrichmentReport(
            model=self._model,
            snapshot_id=snapshot.snapshot_id if snapshot is not None else None,
            items_scanned=len(candidates),
            processed=sum(item.status == "processed" for item in results),
            skipped_cached=sum(item.status == "skipped_cached" for item in results),
            failed=sum(item.status == "failed" for item in results),
            per_kind=self._aggregate(entries),
            dry_run=query.dry_run,
            previews=tuple(previews),
            results=tuple(results),
        )

    def _select(
        self,
        snapshot: RegistrySnapshot | None,
        query: ResourceEnrichmentQuery,
    ) -> list[Candidate]:
        if snapshot is None:
            return []
        wanted = set(RESOURCE_KINDS)
        selected = [
            candidate
            for candidate in snapshot.candidates
            if candidate.kind.value in wanted and not candidate.stale
        ]
        selected.sort(key=lambda candidate: (-candidate.mention_count, candidate.key))
        if query.limit is not None:
            selected = selected[: query.limit]
        return selected

    def _collect_quotes(self, candidates: list[Candidate]) -> dict[str, tuple[str, ...]]:
        if self._routes is None or not candidates:
            return {}
        wanted: dict[str, str] = {}
        for candidate in candidates:
            for mention_id in candidate.mention_ids:
                wanted[mention_id] = candidate.key
        if not wanted:
            return {}
        quotes: dict[str, list[str]] = {}
        for route in self._routes.iter_all():
            if not wanted:
                break
            for mention in route.mentions:
                key = wanted.pop(mention.mention_id, None)
                if key is None:
                    continue
                quote = " ".join(mention.anchor.quote.split())[:_QUOTE_CHARS]
                bucket = quotes.setdefault(key, [])
                if quote and quote not in bucket and len(bucket) < _MAX_QUOTES:
                    bucket.append(quote)
        return {key: tuple(values) for key, values in quotes.items()}

    def _complete_text(self, user_prompt: str, *, system: str = SYSTEM_PROMPT) -> str | None:
        for attempt in range(_MAX_ATTEMPTS):
            try:
                return self._client.complete(system, user_prompt)
            except Exception:
                if attempt + 1 < _MAX_ATTEMPTS:
                    self._sleep(self._retry_backoff * (2**attempt))
        return None

    def _complete(self, user_prompt: str) -> tuple[ResourceEnrichment | None, str | None]:
        error: str | None = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                text = self._client.complete(SYSTEM_PROMPT, user_prompt)
                return ResourceEnrichment.from_payload(extract_json_object(text)), None
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                if attempt + 1 < _MAX_ATTEMPTS:
                    self._sleep(self._retry_backoff * (2**attempt))
        return None, error

    def _entry(
        self,
        candidate: Candidate,
        result: ResourceEnrichment,
    ) -> ResourceEnrichmentIndexEntry:
        return ResourceEnrichmentIndexEntry(
            key=candidate.key,
            kind=candidate.kind.value,
            project_id=candidate.project_id,
            name=result.name,
            url=result.url,
            one_liner=result.one_liner,
            confidence=result.confidence,
            updated_at=self._clock().isoformat(),
        )

    def _aggregate(self, entries: Mapping[str, ResourceEnrichmentIndexEntry]) -> dict[str, int]:
        per_kind = {kind: 0 for kind in RESOURCE_KINDS}
        for entry in entries.values():
            if entry.kind in per_kind:
                per_kind[entry.kind] += 1
        return per_kind

    def _load_index(self) -> dict[str, ResourceEnrichmentIndexEntry]:
        try:
            payload = self._index.load()
        except Exception:
            return {}
        return parse_index(payload)

    def _emit_progress(self, position: int, total: int, status: str) -> None:
        if self._progress is not None:
            self._progress(position, total, status)
