from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import JsonValue

from sourcefolio.application.entity_extraction import iter_repositories
from sourcefolio.application.extraction_ports import ExtractionRepository
from sourcefolio.application.item_note import ItemNoteStore, note_prompt_block
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.llm_ports import ChatClient, LlmCacheStore
from sourcefolio.application.llm_text import (
    BATCH_PROMPT_SUFFIX,
    batch_marker,
    extract_json_object,
    extract_json_objects_by_id,
)
from sourcefolio.application.ports import ArtifactStore, SourcePacketRepository
from sourcefolio.application.project_fit import Project
from sourcefolio.application.registry_ports import RegistryRouteStore
from sourcefolio.application.registry_rank import rank_captures
from sourcefolio.application.repo_catalog import parse_repo_ref
from sourcefolio.application.saved_index import saved_comments, saved_index, saved_str
from sourcefolio.application.slugs import slugify
from sourcefolio.application.visual_note import VisualNoteStore, visual_note_block
from sourcefolio.domain.common import ActorKind, Provenance, content_id
from sourcefolio.domain.registry import (
    AnchorField,
    CandidateKind,
    CandidateMention,
    FitLevel,
    MentionAnchor,
    RegistryRoute,
    RouteVerdict,
)
from sourcefolio.domain.source import ArtifactRole, CaptureId, SourceId, SourcePacket

SYSTEM_PROMPT = (
    "You extract engineering developments from one saved TikTok item for ONE user "
    "project.\n"
    "Return ONLY one JSON object, no prose and no code fences, with this exact shape:\n"
    '{"verdict": "candidate"|"irrelevant"|"insufficient_signal",\n'
    ' "reason": string,\n'
    ' "mentions": [{"name": string, '
    '"kind": "tool"|"library"|"service"|"technique"|"pattern"|"model"|"dataset"|'
    '"repository"|"topic"|"other", "fit": "high"|"medium"|"low", '
    '"quote": string, "field": "description"|"comment"|"ocr"|"caption"|"title", '
    '"comment_index": integer|null}]}\n'
    "Rules:\n"
    "- A mention is a concrete thing the user could adopt in the project.\n"
    "- quote MUST be copied character-for-character from the cited field. No paraphrase, "
    "no ellipsis.\n"
    '- field "comment" requires comment_index (0-based, as printed in the item).\n'
    "- Return at most 3 mentions, most relevant first.\n"
    '- "insufficient_signal" when the text does not let you judge; "irrelevant" only when '
    'it is readable and not useful; otherwise "candidate".\n'
    "- Never invent facts that are absent from the item."
)

BATCH_SYSTEM_PROMPT = SYSTEM_PROMPT + BATCH_PROMPT_SUFFIX

_MAX_ATTEMPTS = 5
_MAX_MENTIONS = 3
_MIN_QUOTE = 8
_MAX_QUOTE = 500
_MIN_SIGNAL_CHARS = 40
_MAX_KEY = 200
_DRY_RUN_PREVIEWS = 2
_FIT_RANK: dict[FitLevel, int] = {FitLevel.HIGH: 3, FitLevel.MEDIUM: 2, FitLevel.LOW: 1}
_MAX_ERROR_VALUE = 50


class _InvalidModelResponse(Exception):
    pass


@dataclass(frozen=True)
class RegistryExtractQuery:
    projects: tuple[Project, ...]
    project_ids: tuple[str, ...] = ()
    collections: tuple[str, ...] = ()
    limit: int | None = None
    max_ocr_kb: int = 20
    max_caption_kb: int = 20
    refresh: bool = False
    new_only: bool = False
    dry_run: bool = False
    concurrency: int = 1
    batch_size: int = 1

    def __post_init__(self) -> None:
        if self.batch_size < 1:
            raise ValueError("batch_size must be at least 1")


@dataclass(frozen=True)
class RegistryExtractItem:
    source_id: SourceId
    capture_id: CaptureId
    project_id: str
    status: Literal["processed", "skipped", "failed"]
    verdict: str | None
    error: str | None


@dataclass(frozen=True)
class RegistryExtractReport:
    projects: tuple[str, ...]
    model: str
    items_scanned: int
    routes_processed: int
    skipped_cached: int
    failed: int
    verdicts: dict[str, int]
    mentions: int
    dropped_anchors: int
    dry_run: bool
    previews: tuple[tuple[str, str], ...]
    results: tuple[RegistryExtractItem, ...]


@dataclass(frozen=True)
class _FieldTexts:
    description: str
    comments: tuple[str, ...]
    ocr: tuple[tuple[str, str], ...]
    caption: tuple[tuple[str, str], ...]
    note: str = ""
    visual: str = ""


@dataclass(frozen=True)
class _Pending:
    packet: SourcePacket
    project: Project
    texts: _FieldTexts
    pre_rank: int
    user_prompt: str
    prompt_fingerprint: str
    cache_key: str


@dataclass(frozen=True)
class _Outcome:
    item: RegistryExtractItem
    mentions: int = 0
    dropped: int = 0
    preview: tuple[str, str] | None = None


def _as_str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _strip_caption(text: str) -> str:
    kept: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped == "WEBVTT" or stripped.startswith("NOTE"):
            continue
        if "-->" in stripped or stripped.isdigit():
            continue
        kept.append(stripped)
    return " ".join(kept)


def _fingerprint(model: str, user_prompt: str) -> str:
    material = f"{model}\x00{SYSTEM_PROMPT}\x00{user_prompt}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _signal_length(texts: _FieldTexts) -> int:
    return (
        len(texts.description.strip())
        + sum(len(comment.strip()) for comment in texts.comments)
        + sum(len(text.strip()) for _, text in texts.ocr)
        + sum(len(text.strip()) for _, text in texts.caption)
        + len(texts.note.strip())
        + len(texts.visual.strip())
    )


def _build_user_prompt(packet: SourcePacket, project: Project, texts: _FieldTexts) -> str:
    lines = [f"Project: {project.id} | {project.name} | {project.description}"]
    profile = project.profile.strip()
    if profile:
        lines.append(f"  Profile: {profile}")
    lines.append(f"URL: {packet.source.canonical_url or 'unknown'}")
    if packet.title:
        lines.append(f"Title: {packet.title}")
    if texts.note:
        lines.append("Structured note (agent inference from the same item):")
        lines.append(texts.note)
    if texts.visual:
        lines.append("Visual reading of the frames (agent inference):")
        lines.append(texts.visual)
    lines.append(f"Description: {texts.description}")
    if any(comment.strip() for comment in texts.comments):
        lines.append("Comments:")
        for index, comment in enumerate(texts.comments):
            if comment.strip():
                lines.append(f"[{index}] {comment}")
    if texts.ocr:
        lines.append("OCR:")
        lines.append("\n\n".join(text for _, text in texts.ocr))
    if texts.caption:
        lines.append("Captions:")
        lines.append("\n\n".join(text for _, text in texts.caption))
    return "\n".join(lines)


def _kind(value: object) -> CandidateKind:
    if isinstance(value, str):
        try:
            return CandidateKind(value)
        except ValueError:
            return CandidateKind.OTHER
    return CandidateKind.OTHER


def _fit(value: object) -> FitLevel:
    if isinstance(value, str):
        try:
            return FitLevel(value)
        except ValueError:
            return FitLevel.LOW
    return FitLevel.LOW


def _field(value: object) -> AnchorField | None:
    if isinstance(value, str):
        try:
            return AnchorField(value)
        except ValueError:
            return None
    return None


def _verdict(payload: Mapping[str, JsonValue]) -> tuple[RouteVerdict, str]:
    raw = payload.get("verdict")
    if not isinstance(raw, str):
        raise _InvalidModelResponse("invalid model response: missing verdict")
    try:
        verdict = RouteVerdict(raw)
    except ValueError:
        raise _InvalidModelResponse(
            f"invalid model response: unrecognized verdict {raw.strip()[:_MAX_ERROR_VALUE]!r}"
        ) from None
    reason = _as_str(payload.get("reason"))
    if verdict == RouteVerdict.INSUFFICIENT_SIGNAL and not reason:
        reason = "insufficient signal"
    return verdict, reason


def _candidate_key(name: str) -> str:
    return slugify(name)[:_MAX_KEY]


def _find_segment(
    segments: tuple[tuple[str, str], ...],
    quote: str,
) -> tuple[str, str] | None:
    for segment_id, text in segments:
        if quote in text:
            return segment_id, text
    return None


def _mention(
    item: Mapping[str, object],
    texts: _FieldTexts,
    packet: SourcePacket,
) -> CandidateMention | None:
    name = _as_str(item.get("name"))
    if not name:
        return None
    kind = _kind(item.get("kind"))
    fit = _fit(item.get("fit"))
    field = _field(item.get("field"))
    if field is None:
        return None
    quote = _as_str(item.get("quote"))
    if len(quote) < _MIN_QUOTE or len(quote) > _MAX_QUOTE:
        return None
    comment_index: int | None = None
    extraction_id: str | None = None
    artifact_id: str | None = None
    if field == AnchorField.COMMENT:
        raw_index = item.get("comment_index")
        if isinstance(raw_index, bool) or not isinstance(raw_index, int):
            return None
        if raw_index < 0 or raw_index >= len(texts.comments):
            return None
        comment_index = raw_index
    if field == AnchorField.DESCRIPTION:
        cited = texts.description
    elif field == AnchorField.COMMENT:
        if comment_index is None:
            return None
        cited = texts.comments[comment_index]
    elif field == AnchorField.TITLE:
        cited = packet.title or ""
    elif field == AnchorField.OCR:
        found = _find_segment(texts.ocr, quote)
        if found is None:
            return None
        segment_id, cited = found
        extraction_id = segment_id
    elif field == AnchorField.CAPTION:
        found = _find_segment(texts.caption, quote)
        if found is None:
            return None
        segment_id, cited = found
        artifact_id = segment_id
    else:
        return None
    start = cited.find(quote)
    if start < 0:
        return None
    anchor = MentionAnchor(
        field=field,
        quote=quote,
        start_char=start,
        end_char=start + len(quote),
        comment_index=comment_index,
        extraction_id=extraction_id,
        artifact_id=artifact_id,
    )
    key = _candidate_key(name)
    body: dict[str, object] = {
        "candidate_key": key,
        "kind": kind,
        "title": name,
        "fit": fit,
        "anchor": anchor.model_dump(mode="json"),
    }
    return CandidateMention(
        mention_id=content_id("men", body),
        candidate_key=key,
        kind=kind,
        title=name,
        fit=fit,
        anchor=anchor,
    )


def _llm_mentions(
    value: JsonValue,
    texts: _FieldTexts,
    packet: SourcePacket,
) -> tuple[tuple[CandidateMention, ...], int]:
    if not isinstance(value, list):
        return (), 0
    mentions: list[CandidateMention] = []
    dropped = 0
    for item in value[:_MAX_MENTIONS]:
        if not isinstance(item, dict):
            dropped += 1
            continue
        mention = _mention(item, texts, packet)
        if mention is None:
            dropped += 1
            continue
        mentions.append(mention)
    return tuple(mentions), dropped


def _repository_mentions(
    texts: _FieldTexts,
    existing: set[str],
) -> tuple[CandidateMention, ...]:
    seen = set(existing)
    sources: list[tuple[AnchorField, int | None, str | None, str | None, str]] = [
        (AnchorField.DESCRIPTION, None, None, None, texts.description)
    ]
    sources.extend(
        (AnchorField.COMMENT, index, None, None, comment)
        for index, comment in enumerate(texts.comments)
    )
    sources.extend(
        (AnchorField.OCR, None, segment_id, None, text) for segment_id, text in texts.ocr
    )
    sources.extend(
        (AnchorField.CAPTION, None, None, segment_id, text) for segment_id, text in texts.caption
    )
    mentions: list[CandidateMention] = []
    for field, comment_index, extraction_id, artifact_id, text in sources:
        for match in iter_repositories(text):
            ref = parse_repo_ref(match.url)
            if ref is None:
                continue
            key = f"repo:{ref.key}"
            if key in seen or len(key) > _MAX_KEY:
                continue
            quote = text[match.start_char : match.end_char]
            if len(quote) < _MIN_QUOTE or len(quote) > _MAX_QUOTE:
                continue
            seen.add(key)
            anchor = MentionAnchor(
                field=field,
                quote=quote,
                start_char=match.start_char,
                end_char=match.end_char,
                comment_index=comment_index,
                extraction_id=extraction_id,
                artifact_id=artifact_id,
            )
            body: dict[str, object] = {
                "candidate_key": key,
                "kind": CandidateKind.REPOSITORY,
                "title": match.url,
                "fit": FitLevel.LOW,
                "anchor": anchor.model_dump(mode="json"),
            }
            mentions.append(
                CandidateMention(
                    mention_id=content_id("men", body),
                    candidate_key=key,
                    kind=CandidateKind.REPOSITORY,
                    title=match.url,
                    fit=FitLevel.LOW,
                    anchor=anchor,
                )
            )
    return tuple(mentions)


def _interpret(
    payload: Mapping[str, JsonValue],
    texts: _FieldTexts,
    packet: SourcePacket,
) -> tuple[RouteVerdict, str, tuple[CandidateMention, ...], int]:
    verdict, reason = _verdict(payload)
    if verdict != RouteVerdict.CANDIDATE:
        return verdict, reason, (), 0
    mentions, dropped = _llm_mentions(payload.get("mentions"), texts, packet)
    repo_mentions = _repository_mentions(texts, {mention.candidate_key for mention in mentions})
    combined = mentions + repo_mentions
    if not combined:
        return RouteVerdict.INSUFFICIENT_SIGNAL, "no verbatim anchor", (), dropped
    return verdict, reason, combined, dropped


def _best_fit(mentions: tuple[CandidateMention, ...]) -> FitLevel:
    return max(
        (mention.fit for mention in mentions),
        key=lambda fit: _FIT_RANK[fit],
        default=FitLevel.LOW,
    )


class RegistryExtractor:
    def __init__(
        self,
        *,
        packets: SourcePacketRepository,
        artifacts: ArtifactStore,
        extractions: ExtractionRepository,
        client: ChatClient,
        cache: LlmCacheStore,
        routes: RegistryRouteStore,
        projects: tuple[Project, ...],
        model: str,
        clock: Callable[[], datetime],
        visual_notes: VisualNoteStore | None = None,
        retry_backoff_seconds: float = 0.0,
        progress: Callable[[str], None] | None = None,
        notes: ItemNoteStore | None = None,
    ) -> None:
        self._packets = packets
        self._artifacts = artifacts
        self._extractions = extractions
        self._client = client
        self._cache = cache
        self._routes = routes
        self._projects = projects
        self._model = model
        self._clock = clock
        self._retry_backoff = retry_backoff_seconds
        self._progress = progress
        self._notes = notes
        self._visual_notes = visual_notes

    def run(self, query: RegistryExtractQuery) -> RegistryExtractReport:
        projects = self._selected_projects(query)
        routed: set[tuple[str, str, str]] = set()
        if query.new_only:
            routed = {
                (route.source_id, route.capture_id, route.project_id)
                for route in self._routes.iter_all()
                if route.model == self._model
            }
        selected, pre_ranks, routed_packets = self._select(query, projects, routed)
        verdicts = {verdict.value: 0 for verdict in RouteVerdict}
        results: list[RegistryExtractItem] = []
        previews: list[tuple[str, str]] = []
        mentions_total = 0
        dropped_total = 0
        total = (len(selected) + len(routed_packets)) * len(projects)
        position = 0
        for packet in routed_packets:
            for project in projects:
                position += 1
                item = _item(packet, project.id, "skipped", None)
                results.append(item)
                self._emit_progress(position, total, item)
        texts_by_capture = {packet.capture_id: self._texts(packet, query) for packet in selected}
        tasks = [(packet, project) for packet in selected for project in projects]

        def work(task: tuple[SourcePacket, Project]) -> _Outcome:
            packet, project = task
            return self._process(
                packet=packet,
                project=project,
                texts=texts_by_capture[packet.capture_id],
                pre_rank=pre_ranks[packet.capture_id],
                query=query,
                previews=[],
                routed=routed,
            )

        if query.batch_size > 1 and not query.dry_run and len(tasks) > 1:
            chunks = [
                tasks[index : index + query.batch_size]
                for index in range(0, len(tasks), query.batch_size)
            ]
            if query.concurrency == 1 or len(chunks) <= 1:
                grouped = [
                    self._process_batch(
                        chunk,
                        texts_by_capture=texts_by_capture,
                        pre_ranks=pre_ranks,
                        query=query,
                        routed=routed,
                    )
                    for chunk in chunks
                ]
            else:
                with ThreadPoolExecutor(max_workers=query.concurrency) as pool:
                    futures = [
                        pool.submit(
                            self._process_batch,
                            chunk,
                            texts_by_capture=texts_by_capture,
                            pre_ranks=pre_ranks,
                            query=query,
                            routed=routed,
                        )
                        for chunk in chunks
                    ]
                    grouped = [future.result() for future in futures]
            outcomes = [outcome for group in grouped for outcome in group]
        elif query.concurrency == 1 or query.dry_run or len(tasks) <= 1:
            outcomes = [work(task) for task in tasks]
        else:
            with ThreadPoolExecutor(max_workers=query.concurrency) as pool:
                single_futures = [pool.submit(work, task) for task in tasks]
                outcomes = [future.result() for future in single_futures]
        for outcome in outcomes:
            position += 1
            results.append(outcome.item)
            if outcome.preview is not None and len(previews) < 2:
                previews.append(outcome.preview)
            mentions_total += outcome.mentions
            dropped_total += outcome.dropped
            if outcome.item.verdict is not None:
                verdicts[outcome.item.verdict] += 1
            self._emit_progress(position, total, outcome.item)
        return RegistryExtractReport(
            projects=tuple(project.id for project in projects),
            model=self._model,
            items_scanned=len(selected),
            routes_processed=sum(item.status == "processed" for item in results),
            skipped_cached=sum(item.status == "skipped" for item in results),
            failed=sum(item.status == "failed" for item in results),
            verdicts=verdicts,
            mentions=mentions_total,
            dropped_anchors=dropped_total,
            dry_run=query.dry_run,
            previews=tuple(previews),
            results=tuple(results),
        )

    def _process(
        self,
        *,
        packet: SourcePacket,
        project: Project,
        texts: _FieldTexts,
        pre_rank: int,
        query: RegistryExtractQuery,
        previews: list[tuple[str, str]],
        routed: set[tuple[str, str, str]],
    ) -> _Outcome:
        prepared = self._prepare(
            packet=packet,
            project=project,
            texts=texts,
            pre_rank=pre_rank,
            query=query,
            previews=previews,
            routed=routed,
            cache_model=self._cache_model(query.batch_size),
        )
        if isinstance(prepared, _Outcome):
            return prepared
        payload, error = self._complete(prepared.user_prompt)
        if payload is None:
            return _Outcome(
                item=_item(prepared.packet, prepared.project.id, "failed", None, error=error)
            )
        return self._finish(prepared, payload)

    def _prepare(
        self,
        *,
        packet: SourcePacket,
        project: Project,
        texts: _FieldTexts,
        pre_rank: int,
        query: RegistryExtractQuery,
        previews: list[tuple[str, str]],
        routed: set[tuple[str, str, str]],
        cache_model: str,
    ) -> _Outcome | _Pending:
        if query.new_only and (packet.source_id, packet.capture_id, project.id) in routed:
            return _Outcome(item=_item(packet, project.id, "skipped", None))
        user_prompt = _build_user_prompt(packet, project, texts)
        prompt_fingerprint = _fingerprint(self._model, user_prompt)
        route_id = _route_id(packet, project.id, self._model, prompt_fingerprint)
        try:
            existing = self._routes.get(route_id)
        except Exception:
            existing = None
        if existing is not None:
            return _Outcome(
                item=_item(packet, project.id, "skipped", existing.verdict),
                mentions=len(existing.mentions),
            )
        if _signal_length(texts) < _MIN_SIGNAL_CHARS:
            route = self._route(
                packet=packet,
                project_id=project.id,
                prompt_fingerprint=prompt_fingerprint,
                verdict=RouteVerdict.INSUFFICIENT_SIGNAL,
                reason="not enough text",
                mentions=(),
                pre_rank=pre_rank,
                provenance=Provenance(
                    actor_kind=ActorKind.TOOL,
                    actor_id="registry-extract",
                    method="metadata",
                ),
            )
            if not query.dry_run:
                self._routes.save(route)
            return _Outcome(
                item=_item(packet, project.id, "processed", RouteVerdict.INSUFFICIENT_SIGNAL)
            )
        suffix = "" if cache_model == self._model else f"#{cache_model}"
        cache_key = f"{packet.capture_id}__{project.id}__{prompt_fingerprint}{suffix}"
        payload: Mapping[str, JsonValue] | None = None
        if not query.refresh:
            try:
                payload = self._cache.load(cache_key)
            except Exception:
                payload = None
        if payload is not None:
            return self._cached_outcome(
                packet=packet,
                project_id=project.id,
                prompt_fingerprint=prompt_fingerprint,
                texts=texts,
                payload=payload,
                pre_rank=pre_rank,
                query=query,
            )
        if query.dry_run:
            preview = None
            if len(previews) < _DRY_RUN_PREVIEWS:
                preview = (SYSTEM_PROMPT, user_prompt)
            return _Outcome(
                item=_item(packet, project.id, "processed", None),
                preview=preview,
            )
        return _Pending(
            packet=packet,
            project=project,
            texts=texts,
            pre_rank=pre_rank,
            user_prompt=user_prompt,
            prompt_fingerprint=prompt_fingerprint,
            cache_key=cache_key,
        )

    def _finish(self, pending: _Pending, payload: Mapping[str, JsonValue]) -> _Outcome:
        try:
            verdict, reason, mentions, dropped = _interpret(payload, pending.texts, pending.packet)
        except _InvalidModelResponse as exc:
            return _Outcome(
                item=_item(pending.packet, pending.project.id, "failed", None, error=str(exc))
            )
        route = self._route(
            packet=pending.packet,
            project_id=pending.project.id,
            prompt_fingerprint=pending.prompt_fingerprint,
            verdict=verdict,
            reason=reason,
            mentions=mentions,
            pre_rank=pending.pre_rank,
            provenance=Provenance(
                actor_kind=ActorKind.AGENT,
                actor_id=self._model,
                method="chat",
            ),
        )
        self._cache.save(pending.cache_key, payload)
        self._routes.save(route)
        return _Outcome(
            item=_item(pending.packet, pending.project.id, "processed", verdict),
            mentions=len(mentions),
            dropped=dropped,
        )

    def _process_batch(
        self,
        chunk: list[tuple[SourcePacket, Project]],
        *,
        texts_by_capture: Mapping[CaptureId, _FieldTexts],
        pre_ranks: Mapping[str, int],
        query: RegistryExtractQuery,
        routed: set[tuple[str, str, str]],
    ) -> list[_Outcome]:
        cache_model = self._cache_model(query.batch_size)
        prepared: list[_Outcome | _Pending] = [
            self._prepare(
                packet=packet,
                project=project,
                texts=texts_by_capture[packet.capture_id],
                pre_rank=pre_ranks[packet.capture_id],
                query=query,
                previews=[],
                routed=routed,
                cache_model=cache_model,
            )
            for packet, project in chunk
        ]
        outcomes: dict[int, _Outcome] = {
            index: item for index, item in enumerate(prepared) if isinstance(item, _Outcome)
        }
        pending = [
            (index, item) for index, item in enumerate(prepared) if isinstance(item, _Pending)
        ]
        if pending:
            identifiers = [f"{item.packet.source_id}|{item.project.id}" for _, item in pending]
            batched = "\n\n".join(
                f"{batch_marker(identifier)}\n{item.user_prompt}"
                for identifier, (_, item) in zip(identifiers, pending, strict=True)
            )
            text, _error = self._complete_text(batched, system=BATCH_SYSTEM_PROMPT)
            objects = extract_json_objects_by_id(text or "", identifiers)
            for identifier, (index, item) in zip(identifiers, pending, strict=True):
                payload = objects.get(identifier)
                if payload is not None:
                    try:
                        _verdict(payload)
                    except _InvalidModelResponse:
                        payload = None
                if payload is None:
                    outcomes[index] = self._process(
                        packet=item.packet,
                        project=item.project,
                        texts=item.texts,
                        pre_rank=item.pre_rank,
                        query=query,
                        previews=[],
                        routed=routed,
                    )
                    continue
                outcomes[index] = self._finish(item, payload)
        return [outcomes[index] for index in range(len(chunk))]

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
                    time.sleep(self._retry_backoff * (2**attempt))
        return None, error

    def _cached_outcome(
        self,
        *,
        packet: SourcePacket,
        project_id: str,
        prompt_fingerprint: str,
        texts: _FieldTexts,
        payload: Mapping[str, JsonValue],
        pre_rank: int,
        query: RegistryExtractQuery,
    ) -> _Outcome:
        try:
            verdict, reason, mentions, dropped = _interpret(payload, texts, packet)
        except _InvalidModelResponse as exc:
            return _Outcome(item=_item(packet, project_id, "failed", None, error=str(exc)))
        route = self._route(
            packet=packet,
            project_id=project_id,
            prompt_fingerprint=prompt_fingerprint,
            verdict=verdict,
            reason=reason,
            mentions=mentions,
            pre_rank=pre_rank,
            provenance=Provenance(
                actor_kind=ActorKind.AGENT,
                actor_id=self._model,
                method="chat",
            ),
        )
        if not query.dry_run:
            self._routes.save(route)
        return _Outcome(
            item=_item(packet, project_id, "skipped", verdict),
            mentions=len(mentions),
            dropped=dropped,
        )

    def _complete(self, user_prompt: str) -> tuple[dict[str, JsonValue] | None, str | None]:
        error: str | None = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                text = self._client.complete(SYSTEM_PROMPT, user_prompt)
                return extract_json_object(text), None
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                if attempt + 1 < _MAX_ATTEMPTS:
                    time.sleep(self._retry_backoff * (2**attempt))
        return None, error

    def _route(
        self,
        *,
        packet: SourcePacket,
        project_id: str,
        prompt_fingerprint: str,
        verdict: RouteVerdict,
        reason: str,
        mentions: tuple[CandidateMention, ...],
        pre_rank: int,
        provenance: Provenance,
    ) -> RegistryRoute:
        identity = _route_identity(packet, project_id, self._model, prompt_fingerprint)
        return RegistryRoute(
            route_id=content_id("rt", identity),
            source_id=packet.source_id,
            capture_id=packet.capture_id,
            source_url=packet.source.canonical_url or "",
            source_title=packet.title or "",
            project_id=project_id,
            model=self._model,
            prompt_fingerprint=prompt_fingerprint,
            verdict=verdict,
            reason=reason,
            mentions=mentions,
            fit=_best_fit(mentions),
            pre_rank=max(pre_rank, 0),
            captured_at=packet.captured_at,
            provenance=provenance,
            created_at=self._clock(),
            limitations=(),
        )

    def _texts(self, packet: SourcePacket, query: RegistryExtractQuery) -> _FieldTexts:
        saved = saved_index(packet)
        description = saved_str(saved, "desc") or ""
        comments = tuple(saved_str(comment, "text") or "" for comment in saved_comments(saved))
        return _FieldTexts(
            description=description,
            comments=comments,
            ocr=self._ocr(packet.capture_id, query.max_ocr_kb),
            caption=self._caption(packet, query.max_caption_kb),
            note=self._note(packet.capture_id),
            visual=self._visual(packet.capture_id),
        )

    def _note(self, capture_id: CaptureId) -> str:
        if self._notes is None:
            return ""
        note = self._notes.for_capture(capture_id)
        if note is None:
            return ""
        return note_prompt_block(note)

    def _visual(self, capture_id: CaptureId) -> str:
        if self._visual_notes is None:
            return ""
        try:
            notes = self._visual_notes.for_capture(capture_id)
        except Exception:
            return ""
        return visual_note_block(notes)

    def _ocr(self, capture_id: CaptureId, max_ocr_kb: int) -> tuple[tuple[str, str], ...]:
        segments: list[tuple[str, str]] = []
        budget = max_ocr_kb * 1024
        used = 0
        for record in self._extractions.iter_for_capture(capture_id):
            text = record.text.strip()
            if not text:
                continue
            size = len(text.encode("utf-8")) + (1 if segments else 0)
            if used + size > budget:
                break
            used += size
            segments.append((record.extraction_id, text))
        return tuple(segments)

    def _caption(self, packet: SourcePacket, max_caption_kb: int) -> tuple[tuple[str, str], ...]:
        segments: list[tuple[str, str]] = []
        budget = max_caption_kb * 1024
        used = 0
        for artifact in packet.artifacts:
            if artifact.role != ArtifactRole.CAPTION_TEXT:
                continue
            stream = self._artifacts.open(artifact.artifact_id)
            try:
                raw = stream.read()
            finally:
                stream.close()
            text = _strip_caption(raw.decode("utf-8", errors="replace"))
            if not text:
                continue
            size = len(text.encode("utf-8")) + (1 if segments else 0)
            if used + size > budget:
                break
            used += size
            segments.append((artifact.artifact_id, text))
        return tuple(segments)

    def _select(
        self,
        query: RegistryExtractQuery,
        projects: tuple[Project, ...],
        routed: set[tuple[str, str, str]],
    ) -> tuple[list[SourcePacket], dict[str, int], list[SourcePacket]]:
        latest = latest_capture_per_source(self._packets.iter_packets())
        candidates = list(latest.values())
        if query.collections:
            wanted = {name.casefold() for name in query.collections}
            candidates = [
                packet
                for packet in candidates
                if wanted & {item.name.casefold() for item in packet.collections}
            ]
        routed_packets: list[SourcePacket] = []
        if query.new_only and projects:
            routed_packets = [
                packet
                for packet in candidates
                if all(
                    (packet.source_id, packet.capture_id, project.id) in routed
                    for project in projects
                )
            ]
            candidates = [
                packet
                for packet in candidates
                if not all(
                    (packet.source_id, packet.capture_id, project.id) in routed
                    for project in projects
                )
            ]
        ranked = rank_captures(candidates, self._extractions, max_ocr_kb=query.max_ocr_kb)
        by_capture = {packet.capture_id: packet for packet in candidates}
        scores = {score.capture_id: score.score for score in ranked}
        ordered = [
            by_capture[score.capture_id] for score in ranked if score.capture_id in by_capture
        ]
        if query.limit is not None:
            ordered = ordered[: query.limit]
        return ordered, scores, routed_packets

    def _selected_projects(self, query: RegistryExtractQuery) -> tuple[Project, ...]:
        if not query.project_ids:
            return query.projects
        wanted = set(query.project_ids)
        return tuple(project for project in query.projects if project.id in wanted)

    def _emit_progress(self, position: int, total: int, item: RegistryExtractItem) -> None:
        if self._progress is None:
            return
        label = item.verdict or item.status
        self._progress(f"[{position}/{total}] {item.project_id} {label}")


def _route_identity(
    packet: SourcePacket,
    project_id: str,
    model: str,
    prompt_fingerprint: str,
) -> dict[str, str]:
    return {
        "source_id": packet.source_id,
        "capture_id": packet.capture_id,
        "project_id": project_id,
        "model": model,
        "prompt_fingerprint": prompt_fingerprint,
    }


def _route_id(
    packet: SourcePacket,
    project_id: str,
    model: str,
    prompt_fingerprint: str,
) -> str:
    return content_id("rt", _route_identity(packet, project_id, model, prompt_fingerprint))


def _item(
    packet: SourcePacket,
    project_id: str,
    status: Literal["processed", "skipped", "failed"],
    verdict: RouteVerdict | None,
    *,
    error: str | None = None,
) -> RegistryExtractItem:
    return RegistryExtractItem(
        source_id=packet.source_id,
        capture_id=packet.capture_id,
        project_id=project_id,
        status=status,
        verdict=None if verdict is None else verdict.value,
        error=error,
    )


def report_to_dict(report: RegistryExtractReport) -> dict[str, object]:
    return {
        "projects": list(report.projects),
        "model": report.model,
        "items_scanned": report.items_scanned,
        "routes_processed": report.routes_processed,
        "skipped_cached": report.skipped_cached,
        "failed": report.failed,
        "verdicts": dict(report.verdicts),
        "mentions": report.mentions,
        "dropped_anchors": report.dropped_anchors,
        "dry_run": report.dry_run,
        "results": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "project_id": item.project_id,
                "status": item.status,
                "verdict": item.verdict,
                "error": item.error,
            }
            for item in report.results
        ],
    }
