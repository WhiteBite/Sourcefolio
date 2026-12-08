from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast
from urllib.parse import parse_qs, urlparse

from sourcefolio.application.ask import AskQuery, AskRunner, ask_to_dict
from sourcefolio.application.candidate_notes import CandidateDecisionWriter
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.note import NoteWriter
from sourcefolio.application.outcomes import (
    OutcomeDraft,
    OutcomeKind,
    OutcomeLog,
    OutcomeScaffolder,
)
from sourcefolio.application.ports import ArtifactStore, SourcePacketRepository
from sourcefolio.application.projection_ports import HumanNoteReadWriter
from sourcefolio.application.query_log import QueryLog
from sourcefolio.application.registry_queue import (
    QueueCandidate,
    RegistryQueueBuilder,
)
from sourcefolio.application.search import LexicalSearchIndex, SearchIndexBuilder, SearchResult
from sourcefolio.application.ui_view import (
    AspectReaderLike,
    ClassificationReaderLike,
    UiViewProjection,
    display_title_for,
    registry_view,
)
from sourcefolio.domain.registry import DecisionStatus
from sourcefolio.domain.source import CaptureStatus, SourceKind, SourcePacket

_ARTIFACT_PATH = re.compile(r"^/artifacts/(art_[0-9a-f]{64})$")
_ARTIFACT_ID = re.compile(r"^art_[0-9a-f]{64}$")
_MAX_BODY_BYTES = 64 * 1024
_CHUNK_BYTES = 64 * 1024
_STATUSES = ("inbox", "keep", "drop", "done")
_CLEARABLE = ("my_title", "why_saved")
_CONTENT_TYPES = {
    "image/jpeg": "image/jpeg",
    "image/png": "image/png",
    "image/webp": "image/webp",
    "image/gif": "image/gif",
    "video/mp4": "video/mp4",
    "video/webm": "video/webm",
}

_UNSET = object()


class _Context:
    def __init__(
        self,
        *,
        projection: UiViewProjection,
        artifacts: ArtifactStore,
        notes: NoteWriter,
        packets: Mapping[str, SourcePacket],
        registry: RegistryQueueBuilder | None = None,
        decision_writer: CandidateDecisionWriter | None = None,
        packets_repository: SourcePacketRepository | None = None,
        search_builder: SearchIndexBuilder | None = None,
        ask_runner: AskRunner | None = None,
        query_log: QueryLog | None = None,
        classification: ClassificationReaderLike | None = None,
        projects: Mapping[str, str] | None = None,
        aspect_reader: AspectReaderLike | None = None,
        aspect_tags: tuple[str, ...] = (),
        outcome_store: HumanNoteReadWriter | None = None,
        min_refresh_interval: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        stamp: Callable[[], object] | None = None,
    ) -> None:
        self.projection = projection
        self.artifacts = artifacts
        self.notes = notes
        self.packets = dict(packets)
        self.registry = registry
        self.decision_writer = decision_writer
        self.packets_repository = packets_repository
        self.search_builder = search_builder
        self.ask_runner = ask_runner
        self.query_log = query_log
        self.classification = classification
        self.projects = dict(projects) if projects is not None else {}
        self.aspect_reader = aspect_reader
        self.aspect_tags = aspect_tags
        self.outcome_store = outcome_store
        self.media_types = {
            artifact.artifact_id: artifact.media_type
            for packet in packets.values()
            for artifact in packet.artifacts
        }
        self._min_refresh_interval = min_refresh_interval
        self._clock = clock
        self._stamp = stamp or (lambda: None)
        self._document: bytes | None = None
        self._document_stamp: object = _UNSET
        self._search_index: LexicalSearchIndex | None = None
        self._search_index_stamp: object = _UNSET
        self._document_gzip: bytes | None = None
        self._document_gzip_stamp: object = _UNSET
        self._last_refresh: float | None = None
        self._rebuild_active = False
        self._last_rebuild_start = 0.0
        self._refresh_active = False
        self._throttle_lock = threading.Lock()
        self.render_lock = threading.Lock()
        self.note_lock = threading.Lock()
        self.decision_lock = threading.Lock()
        self.search_lock = threading.Lock()
        self.outcome_lock = threading.Lock()

    def refresh_packets_async(self) -> None:
        with self._throttle_lock:
            now = self._clock()
            last = self._last_refresh
            if last is not None and now - last < self._min_refresh_interval:
                return
            if self._refresh_active:
                return
            self._last_refresh = now
            self._refresh_active = True

        def run() -> None:
            try:
                self.refresh_packets(force=True)
            finally:
                self._refresh_active = False

        threading.Thread(target=run, daemon=True).start()

    def refresh_packets(self, *, force: bool = False) -> None:
        repository = self.packets_repository
        if repository is None:
            return
        with self._throttle_lock:
            now = self._clock()
            last = self._last_refresh
            throttled = not force and last is not None and now - last < self._min_refresh_interval
            if throttled:
                return
            self._last_refresh = now
        media_types: dict[str, str] = {}

        def tracked() -> Iterator[SourcePacket]:
            for packet in repository.iter_packets():
                for artifact in packet.artifacts:
                    media_types[artifact.artifact_id] = artifact.media_type
                yield packet

        packets = latest_capture_per_source(tracked())
        with self.render_lock:
            self.packets = dict(packets)
            self.media_types = media_types

    def request_rebuild(self) -> None:
        with self.render_lock:
            self._last_rebuild_start = 0.0
        self._ensure_async_rebuild()

    def _stamp_snapshot(self) -> tuple[object, tuple[tuple[str, object], ...]]:
        return (
            self._stamp(),
            tuple(
                sorted((source_id, packet.capture_id) for source_id, packet in self.packets.items())
            ),
        )

    def _rebuild_document(self) -> None:
        try:
            with self.render_lock:
                packets = list(self.packets.values())
                stamp = self._stamp_snapshot()
            rendered = self.projection.render(packets).content.encode()
            compressed = gzip.compress(rendered, compresslevel=6)
            with self.render_lock:
                self._document = rendered
                self._document_stamp = stamp
                self._document_gzip = compressed
                self._document_gzip_stamp = stamp
        finally:
            with self.render_lock:
                self._rebuild_active = False

    def _ensure_async_rebuild(self) -> None:
        with self.render_lock:
            stamp = self._stamp_snapshot()
            fresh = self._document is not None and stamp == self._document_stamp
            if fresh or self._rebuild_active:
                return
            now = self._clock()
            previous = self._document_stamp
            packets_changed = (
                isinstance(previous, tuple) and len(previous) == 2 and stamp[1] != previous[1]
            )
            throttled = (
                self._document is not None
                and not packets_changed
                and now - self._last_rebuild_start < 15.0
            )
            if throttled:
                return
            self._rebuild_active = True
            self._last_rebuild_start = now
        threading.Thread(target=self._rebuild_document, daemon=True).start()

    def document(self) -> bytes:
        with self.render_lock:
            stamp = self._stamp_snapshot()
            needs = self._document is None or stamp != self._document_stamp
        if needs:
            self._rebuild_document()
        with self.render_lock:
            document = self._document
        if document is None:
            raise RuntimeError("document render failed")
        return document

    def stale_document(self) -> bytes | None:
        self._ensure_async_rebuild()
        with self.render_lock:
            return self._document

    def stale_gzip_document(self) -> bytes | None:
        self._ensure_async_rebuild()
        with self.render_lock:
            return self._document_gzip

    def start_warmup(self) -> None:
        def warm() -> None:
            self._ensure_async_rebuild()
            builder = self.search_builder
            if builder is None:
                return
            try:
                with self.search_lock:
                    if self._search_index is not None:
                        return
                    index = builder.build()
                    self._search_index = index
                    self._search_index_stamp = self._stamp_snapshot()
            except Exception:
                return

        threading.Thread(target=warm, daemon=True).start()

    def document_etag(self) -> str:
        with self.render_lock:
            stamp = self._document_stamp
        return f'"{hashlib.sha256(repr(stamp).encode("utf-8")).hexdigest()[:32]}"'

    def gzip_document(self) -> bytes:
        body = self.document()
        with self.render_lock:
            if self._document_gzip is None or self._document_gzip_stamp != self._document_stamp:
                self._document_gzip = gzip.compress(body, compresslevel=6)
                self._document_gzip_stamp = self._document_stamp
            return self._document_gzip


def _parse_range(header: str | None, size: int) -> tuple[int, int, bool] | None:
    if not header:
        return (0, size - 1, False)
    if not header.startswith("bytes=") or "," in header:
        return None
    start_text, _, end_text = header[len("bytes=") :].strip().partition("-")
    try:
        if start_text:
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
        else:
            length = int(end_text)
            start = max(0, size - length)
            end = size - 1
    except ValueError:
        return None
    if start >= size or start > end:
        return None
    return (start, min(end, size - 1), True)


_LOADING_PAGE = """<!doctype html><meta charset="utf-8">
<meta http-equiv="refresh" content="3">
<title>Собираем архив…</title>
<body style="margin:0;background:#131622;color:#f1f3f9;font-family:system-ui,sans-serif;
display:grid;place-items:center;min-height:100vh">
<div style="text-align:center">
<h1 style="font-size:20px;font-weight:600">Собираем
архив…</h1>
<p style="color:#8b91a5;font-size:14px">Первая сборка после изменений
занимает до полминуты.<br>Страница обновится сама.</p>
</div>
"""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write("ui-serve %s\n" % (format % args))
        sys.stderr.flush()

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    @property
    def _context(self) -> _Context:
        return cast(_UiHttpServer, self.server).context

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._context.refresh_packets_async()
            self._send_document()
            return
        if path == "/api/registry":
            self._send_registry()
            return
        if path == "/api/outcome-check":
            self._outcome_check()
            return
        match = _ARTIFACT_PATH.fullmatch(path)
        if match is not None:
            self._send_artifact(match.group(1))
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/api/note":
            payload = self._read_json()
            if payload is not None:
                self._update_note(payload)
            return
        if path == "/api/candidate":
            if self._context.registry is None or self._context.decision_writer is None:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "registry not configured"},
                )
                return
            payload = self._read_json()
            if payload is not None:
                self._update_candidate(payload)
            return
        if path == "/api/search":
            if self._context.search_builder is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "search not configured"})
                return
            payload = self._read_json()
            if payload is not None:
                self._search(payload)
            return
        if path == "/api/ask":
            if self._context.ask_runner is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "ask not configured"})
                return
            payload = self._read_json()
            if payload is not None:
                self._ask(payload)
            return
        if path == "/api/query-event":
            if self._context.query_log is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "query log not configured"})
                return
            payload = self._read_json()
            if payload is not None:
                self._record_query_event(payload)
            return
        if path == "/api/outcome":
            if self._context.outcome_store is None:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE, {"error": "outcomes not configured"}
                )
                return
            payload = self._read_json()
            if payload is not None:
                self._record_outcome(payload)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _read_json(self) -> dict[str, object] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length <= 0:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "empty body"})
            return None
        if length > _MAX_BODY_BYTES:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "body is too large"})
            return None
        raw = self.rfile.read(length)
        if self.headers.get("X-Sourcefolio") != "1":
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "missing X-Sourcefolio header"})
            return None
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip()
        if content_type != "application/json":
            self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "expected json"})
            return None
        try:
            parsed: object = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid json"})
            return None
        if not isinstance(parsed, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid json"})
            return None
        return {str(key): value for key, value in parsed.items()}

    def _send_registry(self) -> None:
        registry = self._context.registry
        if registry is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "registry not configured"})
            return
        self._send_json(HTTPStatus.OK, registry_view(registry.build()))

    def _query_parts(
        self, payload: dict[str, object]
    ) -> (
        tuple[str, int, str | None, SourceKind | None, CaptureStatus | None, dict[str, object]]
        | None
    ):
        raw_query = payload.get("query")
        if not isinstance(raw_query, str) or not raw_query.strip():
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "query is required"})
            return None
        raw_limit = payload.get("limit", 10)
        if (
            isinstance(raw_limit, bool)
            or not isinstance(raw_limit, int)
            or not 1 <= raw_limit <= 100
        ):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid limit"})
            return None
        raw_collection = payload.get("collection")
        if raw_collection is not None and not isinstance(raw_collection, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid collection"})
            return None
        raw_kind = payload.get("kind")
        if raw_kind is not None and (
            not isinstance(raw_kind, str) or raw_kind not in {item.value for item in SourceKind}
        ):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid kind"})
            return None
        raw_status = payload.get("status")
        if raw_status is not None and (
            not isinstance(raw_status, str)
            or raw_status not in {item.value for item in CaptureStatus}
        ):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid status"})
            return None
        collection = raw_collection.strip() if isinstance(raw_collection, str) else None
        kind = SourceKind(raw_kind) if raw_kind is not None else None
        status = CaptureStatus(raw_status) if raw_status is not None else None
        filters: dict[str, object] = {"limit": raw_limit}
        if collection:
            filters["collection"] = collection
        if kind is not None:
            filters["kind"] = kind.value
        if status is not None:
            filters["status"] = status.value
        return (raw_query.strip(), raw_limit, collection or None, kind, status, filters)

    def _artifact_refs(self, result: SearchResult) -> list[dict[str, object]]:
        packet: SourcePacket | None = None
        repository = self._context.packets_repository
        if repository is not None:
            packet = repository.get(result.source_id, result.capture_id)
        if packet is None:
            candidate = self._context.packets.get(result.source_id)
            if candidate is not None and candidate.capture_id == result.capture_id:
                packet = candidate
        if packet is None:
            return []
        return [
            {
                "artifact_id": artifact.artifact_id,
                "uri": f"/artifacts/{artifact.artifact_id}",
                "role": artifact.role.value,
                "media_type": artifact.media_type,
                "size_bytes": artifact.size_bytes,
            }
            for artifact in packet.artifacts
        ]

    def _search_result_payload(self, result: SearchResult, rank: int) -> dict[str, object]:
        return {
            "rank": rank,
            "source_id": result.source_id,
            "capture_id": result.capture_id,
            "external_id": result.external_id,
            "title": result.title,
            "canonical_url": result.canonical_url,
            "kind": result.kind.value,
            "status": result.status.value,
            "collections": list(result.collections),
            "captured_at": result.captured_at.isoformat(),
            "relevance_score": result.score,
            "snippet": result.snippet,
            "artifacts": self._artifact_refs(result),
        }

    def _search_project(self, payload: dict[str, object]) -> object:
        raw_project = payload.get("project")
        if raw_project is None:
            return None
        if not isinstance(raw_project, str) or not raw_project.strip():
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid project"})
            return _UNSET
        project = raw_project.strip()
        if self._context.classification is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "project filter is not configured"})
            return _UNSET
        if self._context.projects and project not in self._context.projects:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "unknown project"})
            return _UNSET
        return project

    def _search_aspect(self, payload: dict[str, object]) -> object:
        raw_aspect = payload.get("aspect")
        if raw_aspect is None:
            return None
        if not isinstance(raw_aspect, str) or not raw_aspect.strip():
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid aspect"})
            return _UNSET
        aspect = raw_aspect.strip()
        if self._context.aspect_reader is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "aspect filter is not configured"})
            return _UNSET
        if aspect not in self._context.aspect_tags:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "unknown aspect"})
            return _UNSET
        return aspect

    def _search(self, payload: dict[str, object]) -> None:
        parts = self._query_parts(payload)
        if parts is None:
            return
        query, limit, collection, kind, status, filters = parts
        project = self._search_project(payload)
        if project is _UNSET:
            return
        aspect = self._search_aspect(payload)
        if aspect is _UNSET:
            return
        builder = self._context.search_builder
        if builder is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "search not configured"})
            return
        project_filter = None
        if isinstance(project, str):
            filters["project"] = project
            classification = self._context.classification
            if classification is not None:
                project_allowed = classification.source_ids_for_project(project, min_fit="low")
                project_filter = project_allowed.__contains__
        aspect_filter = None
        if isinstance(aspect, str):
            filters["aspect"] = aspect
            aspect_reader = self._context.aspect_reader
            if aspect_reader is not None:
                aspect_allowed = aspect_reader.source_ids_for_aspect(aspect, min_confidence="low")
                aspect_filter = aspect_allowed.__contains__
        started = time.perf_counter()
        try:
            with self._context.search_lock:
                stamp = (
                    self._context._stamp(),
                    tuple(
                        sorted(
                            (source_id, packet.capture_id)
                            for source_id, packet in self._context.packets.items()
                        )
                    ),
                )
                index = self._context._search_index
                if index is None or stamp != self._context._search_index_stamp:
                    index = builder.build()
                    self._context._search_index = index
                    self._context._search_index_stamp = stamp
                results = index.search(
                    query,
                    limit=limit,
                    collection=collection,
                    kind=kind,
                    status=status,
                    project_filter=project_filter,
                    aspect_filter=aspect_filter,
                )
        except ValueError as error:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        duration_ms = (time.perf_counter() - started) * 1000
        query_log = self._context.query_log
        if query_log is not None:
            query_log.record_query(
                "search",
                query=query,
                filters=filters,
                hit_count=len(results),
                duration_ms=duration_ms,
            )
        self._send_json(
            HTTPStatus.OK,
            {
                "query": query,
                "count": len(results),
                "duration_ms": round(duration_ms, 3),
                "results": [
                    self._search_result_payload(result, rank)
                    for rank, result in enumerate(results, start=1)
                ],
            },
        )

    def _ask(self, payload: dict[str, object]) -> None:
        parts = self._query_parts(payload)
        if parts is None:
            return
        query, limit, collection, kind, status, filters = parts
        raw_excerpt_limit = payload.get("excerpt_limit", 3)
        if (
            isinstance(raw_excerpt_limit, bool)
            or not isinstance(raw_excerpt_limit, int)
            or not 0 <= raw_excerpt_limit <= 20
        ):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid excerpt_limit"})
            return
        filters["excerpt_limit"] = raw_excerpt_limit
        runner = self._context.ask_runner
        if runner is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "ask not configured"})
            return
        started = time.perf_counter()
        try:
            report = runner.run(
                AskQuery(
                    query=query,
                    limit=limit,
                    excerpt_limit=raw_excerpt_limit,
                    collection=collection,
                    kind=kind,
                    status=status,
                )
            )
        except ValueError as error:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        duration_ms = (time.perf_counter() - started) * 1000
        query_log = self._context.query_log
        if query_log is not None:
            query_log.record_query(
                "ask",
                query=query,
                filters=filters,
                hit_count=len(report.citations),
                duration_ms=duration_ms,
                status=report.status,
            )
        response = ask_to_dict(report)
        response["provenance"] = "agent_inference"
        response["duration_ms"] = round(duration_ms, 3)
        self._send_json(HTTPStatus.OK, response)

    def _record_query_event(self, payload: dict[str, object]) -> None:
        raw_event = payload.get("event")
        if raw_event not in ("click", "open"):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid event"})
            return
        raw_query = payload.get("query")
        if raw_query is not None and not isinstance(raw_query, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid query"})
            return
        raw_source_id = payload.get("source_id")
        if raw_source_id is not None and not isinstance(raw_source_id, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid source_id"})
            return
        raw_capture_id = payload.get("capture_id")
        if raw_capture_id is not None and not isinstance(raw_capture_id, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid capture_id"})
            return
        raw_rank = payload.get("rank")
        if raw_rank is not None and (
            isinstance(raw_rank, bool) or not isinstance(raw_rank, int) or raw_rank < 1
        ):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid rank"})
            return
        query_log = self._context.query_log
        if query_log is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "query log not configured"})
            return
        query_log.record_event(
            "click" if raw_event == "click" else "open",
            query=raw_query,
            source_id=raw_source_id,
            capture_id=raw_capture_id,
            rank=raw_rank,
        )
        self._send_json(HTTPStatus.OK, {"recorded": True})

    def _outcome_check(self) -> None:
        store = self._context.outcome_store
        if store is None:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "outcomes not configured"})
            return
        query = parse_qs(urlparse(self.path).query)
        source_ids = query.get("source_id", [])
        source_id = source_ids[0] if source_ids else ""
        if not source_id.strip():
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "source_id is required"})
            return
        with self._context.outcome_lock:
            records = OutcomeLog(store, "").records()
        matched = [record for record in records if record.source_id == source_id]
        matched.sort(key=lambda record: record.date, reverse=True)
        self._send_json(
            HTTPStatus.OK,
            {
                "records": [
                    {
                        "path": record.path,
                        "title": record.title,
                        "date": record.date,
                        "kind": record.kind,
                        "rating": record.rating,
                    }
                    for record in matched
                ]
            },
        )

    def _record_outcome(self, payload: dict[str, object]) -> None:
        store = self._context.outcome_store
        if store is None:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "outcomes not configured"})
            return
        source_id = payload.get("source_id")
        if not isinstance(source_id, str) or not source_id.strip():
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "source_id is required"})
            return
        raw_kind = payload.get("kind")
        kinds = {item.value for item in OutcomeKind}
        if not isinstance(raw_kind, str) or raw_kind not in kinds:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid kind"})
            return
        raw_rating = payload.get("rating")
        if raw_rating is not None and (
            isinstance(raw_rating, bool)
            or not isinstance(raw_rating, int)
            or not 1 <= raw_rating <= 5
        ):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid rating"})
            return
        raw_text = payload.get("text")
        if raw_text is not None and not isinstance(raw_text, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid text"})
            return
        packet = self._context.packets.get(source_id)
        if packet is None:
            self._context.refresh_packets(force=True)
            packet = self._context.packets.get(source_id)
        if packet is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown source_id"})
            return
        title = display_title_for(packet, None)
        try:
            draft = OutcomeDraft(
                title=title,
                kind=OutcomeKind(raw_kind),
                date=datetime.now(UTC).date().isoformat(),
                source_id=source_id,
                rating=raw_rating,
                text=raw_text or "",
            )
        except ValueError as error:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        with self._context.outcome_lock:
            created = OutcomeScaffolder(store).scaffold(draft)
        self._send_json(
            HTTPStatus.OK,
            {
                "path": OutcomeScaffolder.path_for(draft),
                "created": created,
                "kind": raw_kind,
                "title": title,
            },
        )
        self._context.request_rebuild()

    def _find_candidate(self, candidate_id: str) -> tuple[str, QueueCandidate] | None:
        registry = self._context.registry
        if registry is None:
            return None
        queue = registry.build()
        for project in queue.projects:
            for candidate in project.candidates:
                if candidate.candidate_id == candidate_id:
                    return (project.project_id, candidate)
        return None

    def _update_candidate(self, payload: dict[str, object]) -> None:
        writer = self._context.decision_writer
        if writer is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "registry not configured"})
            return
        candidate_id = payload.get("candidate_id")
        if not isinstance(candidate_id, str) or not candidate_id:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "candidate_id is required"})
            return
        raw_status = payload.get("status")
        allowed = {item.value for item in DecisionStatus}
        if not isinstance(raw_status, str) or raw_status not in allowed:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid status"})
            return
        rationale = payload.get("rationale")
        if rationale is not None and not isinstance(rationale, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid rationale"})
            return
        approved_by = payload.get("approved_by")
        if approved_by is not None and not isinstance(approved_by, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid approved_by"})
            return
        raw_outcome = payload.get("outcome")
        if raw_outcome is not None and not isinstance(raw_outcome, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid outcome"})
            return
        status = DecisionStatus(raw_status)
        if raw_outcome and status == DecisionStatus.INBOX:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid outcome"})
            return
        if status != DecisionStatus.INBOX and (approved_by is None or not approved_by.strip()):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "approved_by is required"})
            return
        found = self._find_candidate(candidate_id)
        if found is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown candidate_id"})
            return
        project_id, candidate = found
        try:
            with self._context.decision_lock:
                result = writer.set(
                    candidate_id=candidate.candidate_id,
                    project_id=project_id,
                    key=candidate.key,
                    kind=candidate.kind,
                    title=candidate.title,
                    status=status,
                    rationale=rationale or "",
                    approved_by=approved_by,
                    outcome=raw_outcome,
                )
        except ValueError as error:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        self._send_json(
            HTTPStatus.OK,
            {"note": result.note, "created": result.created, "applied": result.applied},
        )
        self._context.request_rebuild()

    def _update_note(self, payload: dict[str, object]) -> None:
        source_id = payload.get("source_id")
        if not isinstance(source_id, str) or not source_id:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "source_id is required"})
            return
        status = payload.get("status")
        if status is not None and status not in _STATUSES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid status"})
            return
        texts: dict[str, str] = {}
        for key in ("my_title", "why_saved"):
            value = payload.get(key)
            if value is None:
                continue
            if not isinstance(value, str):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid {key}"})
                return
            texts[key] = value
        raw_clear = payload.get("clear") or []
        if not isinstance(raw_clear, list) or any(
            not isinstance(entry, str) or entry not in _CLEARABLE for entry in raw_clear
        ):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid clear"})
            return
        packet = self._context.packets.get(source_id)
        if packet is None:
            self._context.refresh_packets(force=True)
            packet = self._context.packets.get(source_id)
        if packet is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown source_id"})
            return
        if status is None and not texts and not raw_clear:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "nothing to set"})
            return
        try:
            with self._context.note_lock:
                result = self._context.notes.set_packet(
                    packet,
                    my_title=texts.get("my_title"),
                    why_saved=texts.get("why_saved"),
                    status=status,
                    clear=tuple(cast(list[str], raw_clear)),
                )
        except ValueError as error:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        response: dict[str, object] = {
            "note": result.note,
            "created": result.created,
            "applied": result.applied,
        }
        if "my_title" in texts or "my_title" in raw_clear:
            response["display_title"] = display_title_for(packet, texts.get("my_title"))
        self._send_json(HTTPStatus.OK, response)
        self._context.request_rebuild()

    def _send_artifact(self, artifact_id: str) -> None:
        if _ARTIFACT_ID.fullmatch(artifact_id) is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown artifact"})
            return
        media_type = self._context.media_types.get(artifact_id)
        if media_type is None:
            self._context.refresh_packets(force=True)
            media_type = self._context.media_types.get(artifact_id)
        if media_type is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown artifact"})
            return
        try:
            stream = self._context.artifacts.open(artifact_id)
        except (OSError, ValueError):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown artifact"})
            return
        with stream:
            size = os.fstat(stream.fileno()).st_size
            span = _parse_range(self.headers.get("Range"), size)
            if span is None:
                self._send_json(
                    HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                    {"error": "invalid range"},
                    {"Content-Range": f"bytes */{size}"},
                )
                return
            start, end, partial = span
            self.send_response(HTTPStatus.PARTIAL_CONTENT if partial else HTTPStatus.OK)
            self.send_header("Content-Type", _CONTENT_TYPES.get(media_type, media_type))
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            stream.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = stream.read(min(_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _send_json(
        self,
        status: HTTPStatus,
        payload: Mapping[str, object],
        headers: Mapping[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, "application/json; charset=utf-8", body, headers)

    def _send_document(self) -> None:
        context = self._context
        accepts_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "")
        body = context.stale_gzip_document() if accepts_gzip else context.stale_document()
        if body is None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            loading = _LOADING_PAGE.encode()
            self.send_header("Content-Length", str(len(loading)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(loading)
            return
        etag = context.document_etag()
        if (self.headers.get("If-None-Match") or "").strip() == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("ETag", etag)
        if accepts_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(body)

    def _send(
        self,
        status: HTTPStatus,
        content_type: str,
        body: bytes,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        compressible = content_type.startswith("text/html") or content_type.startswith(
            "application/json"
        )
        accepts_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "")
        if compressible and accepts_gzip and len(body) > 1024:
            body = gzip.compress(body, compresslevel=6)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Encoding", "gzip")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


class _UiHttpServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], context: _Context) -> None:
        self.context = context
        super().__init__(address, _Handler)


class UiHttpServer:
    def __init__(
        self,
        *,
        projection: UiViewProjection,
        artifacts: ArtifactStore,
        notes: NoteWriter,
        packets: Mapping[str, SourcePacket],
        registry: RegistryQueueBuilder | None = None,
        decision_writer: CandidateDecisionWriter | None = None,
        packets_repository: SourcePacketRepository | None = None,
        search_builder: SearchIndexBuilder | None = None,
        ask_runner: AskRunner | None = None,
        query_log: QueryLog | None = None,
        classification: ClassificationReaderLike | None = None,
        projects: Mapping[str, str] | None = None,
        aspect_reader: AspectReaderLike | None = None,
        aspect_tags: tuple[str, ...] = (),
        outcome_store: HumanNoteReadWriter | None = None,
        host: str = "127.0.0.1",
        port: int = 8765,
        min_refresh_interval: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        stamp: Callable[[], object] | None = None,
    ) -> None:
        self._context = _Context(
            projection=projection,
            artifacts=artifacts,
            notes=notes,
            packets=packets,
            registry=registry,
            decision_writer=decision_writer,
            packets_repository=packets_repository,
            search_builder=search_builder,
            ask_runner=ask_runner,
            query_log=query_log,
            classification=classification,
            projects=projects,
            aspect_reader=aspect_reader,
            aspect_tags=aspect_tags,
            outcome_store=outcome_store,
            min_refresh_interval=min_refresh_interval,
            clock=clock,
            stamp=stamp,
        )
        self._server = _UiHttpServer((host, port), self._context)
        self._context.start_warmup()

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._server.server_address[:2]
        return (str(host), int(port))

    @property
    def sources(self) -> int:
        return len(self._context.packets)

    @property
    def url(self) -> str:
        host, port = self.address
        return f"http://{host}:{port}/"

    def serve_forever(self) -> None:
        self._server.serve_forever()

    def shutdown(self) -> None:
        self._server.shutdown()
        self._server.server_close()
