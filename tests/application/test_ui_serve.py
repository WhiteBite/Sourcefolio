from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest

from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemHumanNoteStore,
    FileSystemSourcePacketRepository,
)
from sourcefolio.adapters.filesystem.extractions import FileSystemExtractionRepository
from sourcefolio.adapters.filesystem.llm_cache import FileSystemLlmCache
from sourcefolio.adapters.filesystem.projections import FileSystemProjectionStore
from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.ask import AskRunner
from sourcefolio.application.aspect_classification import AspectReader
from sourcefolio.application.aspect_fit import AspectAssignment, AspectFitIndexEntry
from sourcefolio.application.classification import ClassificationReader
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.application.evidence_pack import EvidencePackBuilder
from sourcefolio.application.note import NoteWriter
from sourcefolio.application.project_fit import Project, ProjectFitIndexEntry, ProjectFitMatch
from sourcefolio.application.projection_types import GeneratedDocument
from sourcefolio.application.query_log import QueryLog
from sourcefolio.application.search import SearchIndexBuilder
from sourcefolio.application.ui_serve import UiHttpServer, _Context
from sourcefolio.application.ui_view import UiViewProjection
from sourcefolio.domain.common import ActorKind, Provenance
from sourcefolio.domain.source import (
    ArtifactRole,
    CaptureStatus,
    SourceIdentity,
    SourceKind,
    SourcePacket,
)


class _Projection:
    def __init__(self) -> None:
        self.calls = 0

    def render(self, packets: object = None) -> GeneratedDocument:
        self.calls += 1
        return GeneratedDocument(path="index.html", content="ok")


def _context(projection: _Projection, stamp: list[int]) -> _Context:
    return _Context(
        projection=projection,
        artifacts=object(),
        notes=object(),
        packets={},
        stamp=lambda: stamp[0],
    )


def test_document_is_rendered_once_until_stamp_changes() -> None:
    projection = _Projection()
    stamp = [1]
    context = _context(projection, stamp)

    first = context.document()
    second = context.document()

    assert first == b"ok"
    assert first is second
    assert projection.calls == 1

    stamp[0] = 2

    assert context.document() == b"ok"
    assert projection.calls == 2


NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


def _add_packet(archive: Path) -> SourcePacket:
    result = ArchiveCapture(
        artifacts=FileSystemArtifactStore(archive),
        packets=FileSystemSourcePacketRepository(archive),
    ).handle(
        ArchiveCaptureCommand(
            source=SourceIdentity(
                platform="tiktok",
                kind=SourceKind.VIDEO,
                external_id="search-1",
                canonical_url="https://www.tiktok.com/@x/video/search-1",
            ),
            captured_at=NOW,
            collector=Provenance(
                actor_kind=ActorKind.TOOL,
                actor_id="test",
                method="manual",
            ),
            status=CaptureStatus.COMPLETE,
            title="Needle title",
            artifacts=(
                ArtifactPayload(
                    role=ArtifactRole.CAPTION_TEXT,
                    media_type="text/plain",
                    stream=BytesIO(b"needle evidence in the caption"),
                ),
            ),
        )
    )
    return result.packet


def _get_json(base: str, path: str) -> tuple[int, dict[str, object]]:
    request = urllib.request.Request(base + path)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            parsed: dict[str, object] = json.loads(response.read())
            return response.status, parsed
    except urllib.error.HTTPError as error:
        parsed = json.loads(error.read())
        assert isinstance(parsed, dict)
        return error.code, parsed


def _post_json(base: str, path: str, payload: object) -> tuple[int, dict[str, object]]:
    body = json.dumps(payload).encode()
    request = urllib.request.Request(
        base + path,
        data=body,
        headers={"Content-Type": "application/json", "X-Sourcefolio": "1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            parsed: dict[str, object] = json.loads(response.read())
            return response.status, parsed
    except urllib.error.HTTPError as error:
        parsed = json.loads(error.read())
        assert isinstance(parsed, dict)
        return error.code, parsed


@pytest.fixture()
def served_search(tmp_path: Path) -> Iterator[tuple[str, QueryLog, str]]:
    archive = tmp_path / "archive"
    derived = tmp_path / "derived"
    vault = tmp_path / "vault"
    packet = _add_packet(archive)
    source_id = packet.source_id
    packets = FileSystemSourcePacketRepository(archive)
    artifacts = FileSystemArtifactStore(archive)
    extractions = FileSystemExtractionRepository(derived)
    query_log = QueryLog(tmp_path / "control" / "query-log.jsonl")
    server = UiHttpServer(
        projection=UiViewProjection(
            packets=packets,
            artifacts=artifacts,
            store=FileSystemProjectionStore(vault / "_generated" / "sourcefolio"),
            extractions=extractions,
        ),
        artifacts=artifacts,
        notes=NoteWriter(notes=FileSystemHumanNoteStore(vault / "ideas")),
        packets={source_id: packet},
        packets_repository=packets,
        search_builder=SearchIndexBuilder(
            packets=packets,
            artifacts=artifacts,
            extractions=extractions,
        ),
        ask_runner=AskRunner(
            pack_builder=EvidencePackBuilder(
                packets=packets,
                artifacts=artifacts,
                artifact_locator=artifacts,
                extractions=extractions,
            ),
            client=None,
            cache=FileSystemLlmCache(derived),
            model="test-model",
        ),
        query_log=query_log,
        port=0,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.url, query_log, source_id
    finally:
        server.shutdown()
        thread.join(timeout=10)


def test_search_endpoint_returns_ranked_results_and_logs_query(
    served_search: tuple[str, QueryLog, str],
) -> None:
    url, query_log, source_id = served_search

    status, payload = _post_json(url, "api/search", {"query": "needle", "limit": 5})

    assert status == 200
    assert payload["query"] == "needle"
    assert payload["count"] == 1
    results = payload["results"]
    assert isinstance(results, list) and len(results) == 1
    result = results[0]
    assert isinstance(result, dict)
    assert result["rank"] == 1
    assert result["source_id"] == source_id
    assert result["title"] == "Needle title"
    assert "needle evidence" in str(result["snippet"])
    artifacts = result["artifacts"]
    assert isinstance(artifacts, list) and artifacts
    artifact = artifacts[0]
    assert isinstance(artifact, dict)
    assert str(artifact["artifact_id"]).startswith("art_")
    assert str(artifact["uri"]).startswith("/artifacts/art_")

    entries = query_log.read_entries()
    assert len(entries) == 1
    assert entries[0]["entry"] == "query"
    assert entries[0]["kind"] == "search"
    assert entries[0]["query"] == "needle"
    assert entries[0]["hit_count"] == 1
    assert entries[0]["filters"] == {"limit": 5}


def test_search_index_is_built_once_until_stamp_changes(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    derived = tmp_path / "derived"
    vault = tmp_path / "vault"
    packet = _add_packet(archive)
    source_id = packet.source_id
    packets = FileSystemSourcePacketRepository(archive)
    artifacts = FileSystemArtifactStore(archive)
    extractions = FileSystemExtractionRepository(derived)

    class CountingBuilder:
        def __init__(self) -> None:
            self.calls = 0

        def build(self):
            self.calls += 1
            return SearchIndexBuilder(
                packets=packets,
                artifacts=artifacts,
                extractions=extractions,
            ).build()

    builder = CountingBuilder()
    stamp = [1]
    server = UiHttpServer(
        projection=_Projection(),
        artifacts=artifacts,
        notes=NoteWriter(notes=FileSystemHumanNoteStore(vault / "ideas")),
        packets={source_id: packet},
        packets_repository=packets,
        search_builder=builder,
        query_log=QueryLog(tmp_path / "control" / "query-log.jsonl"),
        stamp=lambda: stamp[0],
        port=0,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        first, _ = _post_json(server.url, "api/search", {"query": "needle", "limit": 5})
        second, _ = _post_json(server.url, "api/search", {"query": "needle", "limit": 5})
        assert first == 200 and second == 200
        assert builder.calls == 1
        stamp[0] = 2
        third, _ = _post_json(server.url, "api/search", {"query": "needle", "limit": 5})
        assert third == 200
        assert builder.calls == 2
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_query_event_endpoint_appends_click(
    served_search: tuple[str, QueryLog, str],
) -> None:
    url, query_log, source_id = served_search

    status, payload = _post_json(
        url,
        "api/query-event",
        {
            "event": "click",
            "query": "needle",
            "source_id": source_id,
            "capture_id": "cap_" + "2" * 64,
            "rank": 1,
        },
    )

    assert status == 200
    assert payload == {"recorded": True}
    entries = query_log.read_entries()
    assert len(entries) == 1
    assert entries[0]["entry"] == "event"
    assert entries[0]["kind"] == "click"
    assert entries[0]["source_id"] == source_id
    assert entries[0]["rank"] == 1


def test_ask_endpoint_without_llm_returns_retrieval_only(
    served_search: tuple[str, QueryLog, str],
) -> None:
    url, query_log, _ = served_search

    status, payload = _post_json(url, "api/ask", {"query": "needle"})

    assert status == 200
    assert payload["status"] == "retrieval_only"
    assert payload["grounded"] is False
    assert payload["answer"] == ""
    assert payload["provenance"] == "agent_inference"
    citations = payload["citations"]
    assert isinstance(citations, list) and len(citations) == 1
    citation = citations[0]
    assert isinstance(citation, dict)
    assert citation["title"] == "Needle title"
    limitations = payload["limitations"]
    assert isinstance(limitations, list)
    assert any("Retrieval-only" in str(item) for item in limitations)

    entries = query_log.read_entries()
    assert len(entries) == 1
    assert entries[0]["kind"] == "ask"
    assert entries[0]["status"] == "retrieval_only"
    assert entries[0]["hit_count"] == 1


def test_search_and_ask_reject_empty_query(
    served_search: tuple[str, QueryLog, str],
) -> None:
    url, query_log, _ = served_search

    search_status, search_payload = _post_json(url, "api/search", {"query": "  "})
    ask_status, ask_payload = _post_json(url, "api/ask", {"query": ""})

    assert search_status == 400
    assert search_payload == {"error": "query is required"}
    assert ask_status == 400
    assert ask_payload == {"error": "query is required"}
    assert query_log.read_entries() == ()


def _real_reader(packet: SourcePacket) -> ClassificationReader:
    return ClassificationReader(
        entries={
            packet.source_id: ProjectFitIndexEntry(
                source_id=packet.source_id,
                capture_id=packet.capture_id,
                url="https://www.tiktok.com/@x/video/search-1",
                title="Needle title",
                relevant=True,
                summary="",
                matches=(
                    ProjectFitMatch(
                        project_id="alpha",
                        fit="high",
                        feature="evidence-pack",
                        why="источник про сборку пакетов",
                    ),
                ),
                projects_key="test-key",
                updated_at=NOW.isoformat(),
            )
        },
        projects=(
            Project(id="alpha", name="Alpha Project", description=""),
            Project(id="beta", name="Beta Project", description=""),
        ),
    )


def _aspect_reader(packet: SourcePacket) -> AspectReader:
    return AspectReader(
        entries={
            packet.source_id: AspectFitIndexEntry(
                source_id=packet.source_id,
                capture_id=packet.capture_id,
                url="https://www.tiktok.com/@x/video/search-1",
                title="Needle title",
                aspects=(AspectAssignment(tag="ui-effects", confidence="high"),),
                summary="",
                aspects_key="test-key",
                updated_at=NOW.isoformat(),
            )
        }
    )


@pytest.fixture()
def served_classified(tmp_path: Path) -> Iterator[tuple[str, QueryLog, str, Path]]:
    archive = tmp_path / "archive"
    derived = tmp_path / "derived"
    vault = tmp_path / "vault"
    packet = _add_packet(archive)
    source_id = packet.source_id
    packets = FileSystemSourcePacketRepository(archive)
    artifacts = FileSystemArtifactStore(archive)
    extractions = FileSystemExtractionRepository(derived)
    query_log = QueryLog(tmp_path / "control" / "query-log.jsonl")
    outcomes = vault / "outcomes"
    server = UiHttpServer(
        projection=UiViewProjection(
            packets=packets,
            artifacts=artifacts,
            store=FileSystemProjectionStore(vault / "_generated" / "sourcefolio"),
            extractions=extractions,
        ),
        artifacts=artifacts,
        notes=NoteWriter(notes=FileSystemHumanNoteStore(vault / "ideas")),
        packets={source_id: packet},
        packets_repository=packets,
        search_builder=SearchIndexBuilder(
            packets=packets,
            artifacts=artifacts,
            extractions=extractions,
        ),
        query_log=query_log,
        classification=_real_reader(packet),
        projects={"alpha": "Alpha Project", "beta": "Beta Project"},
        aspect_reader=_aspect_reader(packet),
        aspect_tags=("ui-effects", "llm-feature"),
        outcome_store=FileSystemHumanNoteStore(outcomes),
        port=0,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.url, query_log, source_id, outcomes
    finally:
        server.shutdown()
        thread.join(timeout=10)


def test_search_project_filter_keeps_matching_source(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, query_log, source_id, _ = served_classified

    status, payload = _post_json(
        url, "api/search", {"query": "needle", "limit": 5, "project": "alpha"}
    )

    assert status == 200
    assert payload["count"] == 1
    results = payload["results"]
    assert isinstance(results, list)
    first = results[0]
    assert isinstance(first, dict)
    assert first["source_id"] == source_id
    entries = query_log.read_entries()
    assert len(entries) == 1
    assert entries[0]["filters"] == {"limit": 5, "project": "alpha"}


def test_search_project_filter_drops_unmatched_sources(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, _, _, _ = served_classified

    status, payload = _post_json(url, "api/search", {"query": "needle", "project": "beta"})

    assert status == 200
    assert payload["count"] == 0
    assert payload["results"] == []


def test_search_project_filter_rejects_unknown_project(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, query_log, _, _ = served_classified

    status, payload = _post_json(url, "api/search", {"query": "needle", "project": "gamma"})

    assert status == 400
    assert payload == {"error": "unknown project"}
    assert query_log.read_entries() == ()


def test_search_project_filter_requires_classification(
    served_search: tuple[str, QueryLog, str],
) -> None:
    url, query_log, _ = served_search

    status, payload = _post_json(url, "api/search", {"query": "needle", "project": "alpha"})

    assert status == 400
    assert payload == {"error": "project filter is not configured"}
    assert query_log.read_entries() == ()


def test_search_project_filter_rejects_blank_project(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, _, _, _ = served_classified

    status, payload = _post_json(url, "api/search", {"query": "needle", "project": "  "})

    assert status == 400
    assert payload == {"error": "invalid project"}


def test_search_aspect_filter_keeps_matching_source(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, query_log, source_id, _ = served_classified

    status, payload = _post_json(
        url, "api/search", {"query": "needle", "limit": 5, "aspect": "ui-effects"}
    )

    assert status == 200
    assert payload["count"] == 1
    results = payload["results"]
    assert isinstance(results, list)
    first = results[0]
    assert isinstance(first, dict)
    assert first["source_id"] == source_id
    entries = query_log.read_entries()
    assert len(entries) == 1
    assert entries[0]["filters"] == {"limit": 5, "aspect": "ui-effects"}


def test_search_aspect_filter_drops_unmatched_sources(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, _, _, _ = served_classified

    status, payload = _post_json(url, "api/search", {"query": "needle", "aspect": "llm-feature"})

    assert status == 200
    assert payload["count"] == 0
    assert payload["results"] == []


def test_search_project_and_aspect_filters_intersect(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, _, source_id, _ = served_classified

    status, payload = _post_json(
        url,
        "api/search",
        {"query": "needle", "project": "alpha", "aspect": "ui-effects"},
    )

    assert status == 200
    assert payload["count"] == 1
    results = payload["results"]
    assert isinstance(results, list)
    first = results[0]
    assert isinstance(first, dict)
    assert first["source_id"] == source_id

    empty_status, empty = _post_json(
        url,
        "api/search",
        {"query": "needle", "project": "beta", "aspect": "ui-effects"},
    )
    assert empty_status == 200
    assert empty["count"] == 0


def test_search_aspect_filter_rejects_unknown_aspect(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, query_log, _, _ = served_classified

    status, payload = _post_json(url, "api/search", {"query": "needle", "aspect": "bogus"})

    assert status == 400
    assert payload == {"error": "unknown aspect"}
    assert query_log.read_entries() == ()


def test_search_aspect_filter_requires_reader(
    served_search: tuple[str, QueryLog, str],
) -> None:
    url, query_log, _ = served_search

    status, payload = _post_json(url, "api/search", {"query": "needle", "aspect": "ui-effects"})

    assert status == 400
    assert payload == {"error": "aspect filter is not configured"}
    assert query_log.read_entries() == ()


def test_search_aspect_filter_rejects_blank_aspect(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, _, _, _ = served_classified

    status, payload = _post_json(url, "api/search", {"query": "needle", "aspect": "  "})

    assert status == 400
    assert payload == {"error": "invalid aspect"}


def test_outcome_endpoint_creates_note_once(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, _, source_id, outcomes = served_classified

    status, payload = _post_json(
        url,
        "api/outcome",
        {"source_id": source_id, "kind": "watched", "rating": 4, "text": "годнота"},
    )

    assert status == 200
    assert payload["created"] is True
    assert payload["kind"] == "watched"
    assert payload["title"] == "Needle title"
    path = payload["path"]
    assert isinstance(path, str) and path.endswith(".md")
    written = (outcomes / path).read_text(encoding="utf-8")
    assert "outcome_kind: watched" in written
    assert "rating: 4" in written
    assert "provenance: user_outcome" in written
    assert f"source_id: {source_id}" in written
    assert "годнота" in written

    repeat_status, repeat = _post_json(
        url, "api/outcome", {"source_id": source_id, "kind": "watched", "rating": 4}
    )

    assert repeat_status == 200
    assert repeat["created"] is False
    assert repeat["path"] == path


def test_outcome_check_returns_records_for_source(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, _, source_id, _ = served_classified

    empty_status, empty = _get_json(url, f"api/outcome-check?source_id={source_id}")
    assert empty_status == 200
    assert empty == {"records": []}

    _post_json(
        url,
        "api/outcome",
        {"source_id": source_id, "kind": "watched", "rating": 4},
    )

    status, payload = _get_json(url, f"api/outcome-check?source_id={source_id}")

    assert status == 200
    records = payload["records"]
    assert isinstance(records, list)
    assert len(records) == 1
    record = records[0]
    assert record["kind"] == "watched"
    assert record["rating"] == 4
    assert record["title"] == "Needle title"


def test_outcome_check_requires_source_id(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, _, _, _ = served_classified

    status, payload = _get_json(url, "api/outcome-check")

    assert status == 400
    assert payload == {"error": "source_id is required"}


def test_outcome_kinds_do_not_collide_same_day(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, _, source_id, _ = served_classified

    first_status, first = _post_json(
        url, "api/outcome", {"source_id": source_id, "kind": "watched", "rating": 4}
    )
    second_status, second = _post_json(
        url, "api/outcome", {"source_id": source_id, "kind": "abandoned", "rating": 1}
    )

    assert first_status == 200
    assert second_status == 200
    assert first["created"] is True
    assert second["created"] is True
    assert first["path"] != second["path"]


def test_outcome_endpoint_without_store_is_503(
    served_search: tuple[str, QueryLog, str],
) -> None:
    url, _, source_id = served_search

    status, payload = _post_json(url, "api/outcome", {"source_id": source_id, "kind": "watched"})

    assert status == 503
    assert payload == {"error": "outcomes not configured"}


def test_outcome_endpoint_validates_payload(
    served_classified: tuple[str, QueryLog, str, Path],
) -> None:
    url, _, source_id, _ = served_classified

    missing_status, missing = _post_json(url, "api/outcome", {"kind": "watched"})
    assert missing_status == 400
    assert missing == {"error": "source_id is required"}

    kind_status, kind = _post_json(url, "api/outcome", {"source_id": source_id, "kind": "meh"})
    assert kind_status == 400
    assert kind == {"error": "invalid kind"}

    for bad_rating in (0, 6, "4", True):
        rating_status, rating = _post_json(
            url,
            "api/outcome",
            {"source_id": source_id, "kind": "watched", "rating": bad_rating},
        )
        assert rating_status == 400
        assert rating == {"error": "invalid rating"}

    text_status, text = _post_json(
        url, "api/outcome", {"source_id": source_id, "kind": "watched", "text": 42}
    )
    assert text_status == 400
    assert text == {"error": "invalid text"}

    unknown_status, unknown = _post_json(
        url, "api/outcome", {"source_id": "src_" + "9" * 64, "kind": "watched"}
    )
    assert unknown_status == 404
    assert unknown == {"error": "unknown source_id"}
