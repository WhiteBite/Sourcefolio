from __future__ import annotations

import gzip
import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast

from sourcefolio.application.candidate_notes import CandidateDecisionWriter
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.note import NoteWriter
from sourcefolio.application.ports import ArtifactStore, SourcePacketRepository
from sourcefolio.application.registry_queue import (
    QueueCandidate,
    RegistryQueueBuilder,
)
from sourcefolio.application.ui_view import UiViewProjection, display_title_for, registry_view
from sourcefolio.domain.registry import DecisionStatus
from sourcefolio.domain.source import SourcePacket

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
        self._last_refresh: float | None = None
        self._throttle_lock = threading.Lock()
        self.render_lock = threading.Lock()
        self.note_lock = threading.Lock()
        self.decision_lock = threading.Lock()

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

    def document(self) -> bytes:
        with self.render_lock:
            stamp = (
                self._stamp(),
                tuple(
                    sorted(
                        (source_id, packet.capture_id) for source_id, packet in self.packets.items()
                    )
                ),
            )
            if self._document is None or stamp != self._document_stamp:
                document = self.projection.render(self.packets.values())
                self._document = document.content.encode()
                self._document_stamp = stamp
            return self._document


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


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write("ui-serve %s\n" % (format % args))
        sys.stderr.flush()

    @property
    def _context(self) -> _Context:
        return cast(_UiHttpServer, self.server).context

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._context.refresh_packets()
            self._send(HTTPStatus.OK, "text/html; charset=utf-8", self._context.document())
            return
        if path == "/api/registry":
            self._send_registry()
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
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _read_json(self) -> dict[str, object] | None:
        if self.headers.get("X-Sourcefolio") != "1":
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "missing X-Sourcefolio header"})
            return None
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip()
        if content_type != "application/json":
            self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "expected json"})
            return None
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
        try:
            parsed: object = json.loads(self.rfile.read(length).decode("utf-8"))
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
            min_refresh_interval=min_refresh_interval,
            clock=clock,
            stamp=stamp,
        )
        self._server = _UiHttpServer((host, port), self._context)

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
