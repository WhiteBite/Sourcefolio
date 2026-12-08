from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemHumanNoteStore,
    FileSystemRegistryRouteStore,
    FileSystemRegistrySnapshotStore,
    FileSystemSourcePacketRepository,
)
from sourcefolio.adapters.filesystem.projections import FileSystemProjectionStore
from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.application.item_note import ItemNote, ItemNoteStore
from sourcefolio.application.registry_build import RegistryBuilder, RegistryBuildQuery
from sourcefolio.application.registry_queue import RegistryQueueBuilder
from sourcefolio.application.ui_view import ClassificationReaderLike, UiViewProjection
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
from sourcefolio.domain.source import (
    ArtifactRole,
    CaptureStatus,
    CollectionMembership,
    SourceIdentity,
    SourceKind,
)

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
DATA_MARKER = '<script id="sourcefolio-data" type="application/json">'
REGISTRY_QUOTE = "Alpha Tool is a useful library"


def add_packet(
    root: Path,
    external_id: str,
    title: str | None,
    *,
    status: CaptureStatus = CaptureStatus.COMPLETE,
    limitations: tuple[str, ...] = (),
    media_type: str = "text/plain",
    role: ArtifactRole = ArtifactRole.CAPTION_TEXT,
    saved: dict[str, object] | None = None,
) -> str:
    result = ArchiveCapture(
        artifacts=FileSystemArtifactStore(root),
        packets=FileSystemSourcePacketRepository(root),
    ).handle(
        ArchiveCaptureCommand(
            source=SourceIdentity(
                platform="tiktok",
                kind=SourceKind.VIDEO,
                external_id=external_id,
                canonical_url=f"https://www.tiktok.com/@x/video/{external_id}",
            ),
            captured_at=NOW,
            collector=Provenance(
                actor_kind=ActorKind.TOOL,
                actor_id="yt-dlp",
                method="download",
                version="2026.1",
            ),
            status=status,
            title=title,
            collections=(CollectionMembership(name="Нейронки"),),
            limitations=limitations,
            metadata={"saved_index": saved} if saved is not None else {},
            artifacts=(
                ArtifactPayload(
                    role=role,
                    media_type=media_type,
                    stream=BytesIO(f"payload {external_id}".encode()),
                ),
            ),
        )
    )
    return result.packet.source_id


def extract_payload(html: str) -> dict:
    start = html.index(DATA_MARKER) + len(DATA_MARKER)
    end = html.index("</script>", start)
    return json.loads(html[start:end])


def build_projection(
    archive: Path,
    tmp_path: Path,
    *,
    limit: int | None = None,
    notes: FileSystemHumanNoteStore | None = None,
    registry: RegistryQueueBuilder | None = None,
    item_notes: ItemNoteStore | None = None,
    classification: ClassificationReaderLike | None = None,
    projects: dict[str, str] | None = None,
    aspect_reader: object | None = None,
    aspect_tags: tuple[str, ...] = (),
) -> UiViewProjection:
    return UiViewProjection(
        packets=FileSystemSourcePacketRepository(archive),
        artifacts=FileSystemArtifactStore(archive),
        store=FileSystemProjectionStore(tmp_path / "vault" / "_generated" / "sourcefolio"),
        notes=notes,
        item_notes=item_notes,
        limit=limit,
        registry=registry,
        classification=classification,
        projects=projects,
        aspect_reader=aspect_reader,
        aspect_tags=aspect_tags,
    )


class FakeNoteStore:
    def __init__(self, note: ItemNote | None) -> None:
        self._note = note

    def save(self, note: ItemNote) -> None:
        raise AssertionError("ui must not write notes")

    def for_capture(self, capture_id: str) -> ItemNote | None:
        raise AssertionError("ui must not look up item notes per capture")

    def iter_all(self) -> tuple[ItemNote, ...]:
        return () if self._note is None else (self._note,)


def _note_for(packet: object) -> ItemNote:
    return ItemNote(
        source_id=packet.source_id,
        capture_id=packet.capture_id,
        model="test-model",
        prompt_fingerprint="fp",
        created_at=NOW,
        summary="Разбор ролика про агентов",
        value="Берём идею оркестрации",
        topics=("agents", "llm"),
        kind="tool",
        confidence="high",
        evidence="агентов",
    )


def write_registry(derived: Path, *, project_id: str = "sourcefolio") -> None:
    anchor = MentionAnchor(
        field=AnchorField.DESCRIPTION,
        quote=REGISTRY_QUOTE,
        start_char=0,
        end_char=len(REGISTRY_QUOTE),
    )
    mention = CandidateMention(
        mention_id=content_id(
            "men",
            {
                "candidate_key": "tool/alpha",
                "kind": CandidateKind.TOOL,
                "title": "Alpha Tool",
                "fit": FitLevel.HIGH,
                "anchor": anchor.model_dump(mode="json"),
            },
        ),
        candidate_key="tool/alpha",
        kind=CandidateKind.TOOL,
        title="Alpha Tool",
        fit=FitLevel.HIGH,
        anchor=anchor,
    )
    identity = {
        "source_id": "src_" + "1" * 64,
        "capture_id": "cap_" + "2" * 64,
        "project_id": project_id,
        "model": "test-model",
        "prompt_fingerprint": "0123456789abcdef",
    }
    routes = FileSystemRegistryRouteStore(derived)
    routes.save(
        RegistryRoute(
            route_id=content_id("rt", identity),
            source_id="src_" + "1" * 64,
            capture_id="cap_" + "2" * 64,
            source_url="https://example.com/alpha",
            source_title="Alpha source",
            project_id=project_id,
            model="test-model",
            prompt_fingerprint="0123456789abcdef",
            verdict=RouteVerdict.CANDIDATE,
            mentions=(mention,),
            fit=FitLevel.HIGH,
            pre_rank=5,
            captured_at=NOW,
            provenance=Provenance(
                actor_kind=ActorKind.TOOL,
                actor_id="agent",
                method="registry-test",
            ),
            created_at=NOW,
        )
    )
    RegistryBuilder(
        routes=routes,
        snapshots=FileSystemRegistrySnapshotStore(derived),
        projects={project_id: "Sourcefolio"},
        clock=lambda: NOW,
    ).run(RegistryBuildQuery())


def queue_builder(derived: Path, *, project_id: str = "sourcefolio") -> RegistryQueueBuilder:
    return RegistryQueueBuilder(
        snapshots=FileSystemRegistrySnapshotStore(derived),
        routes=FileSystemRegistryRouteStore(derived),
        projects={project_id: "Sourcefolio"},
    )


def read_page(tmp_path: Path) -> str:
    return (tmp_path / "vault" / "_generated" / "sourcefolio" / "ui" / "index.html").read_text(
        encoding="utf-8"
    )


def test_ui_view_writes_single_self_contained_page(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(
        archive, "1", "Первый ролик", media_type="image/png", role=ArtifactRole.ORIGINAL_IMAGE
    )
    add_packet(
        archive,
        "2",
        "Второй ролик",
        status=CaptureStatus.PARTIAL,
        limitations=("video stream unavailable",),
    )
    projection = build_projection(archive, tmp_path)

    assert projection.rebuild() == 2

    generated = tmp_path / "vault" / "_generated" / "sourcefolio" / "ui"
    assert sorted(path.name for path in generated.iterdir()) == ["index.html", "manifest.json"]
    html = read_page(tmp_path)
    assert html
    assert DATA_MARKER in html
    assert "src_" in html and "cap_" in html

    payload = extract_payload(html)
    assert payload["schema_version"] == "sourcefolio-ui/v1"
    assert payload["generator"] == "sourcefolio"
    assert payload["generator_version"] == "6"
    assert payload["counts"] == {"sources": 2, "complete": 1, "partial": 1}
    assert payload["collections"] == [{"name": "Нейронки", "count": 2}]

    item = payload["items"][0]
    assert set(item) == {
        "source_id",
        "capture_id",
        "title",
        "display_title",
        "snippet",
        "marker",
        "hashtags",
        "thumb_uri",
        "platform",
        "kind",
        "external_id",
        "canonical_url",
        "captured_at",
        "status",
        "media_state",
        "collections",
        "author",
        "video_type",
        "post_created_at",
        "description",
        "stats",
        "collector",
        "limitations",
        "artifacts",
        "derived",
        "annotation",
        "summary",
        "value",
        "topics",
        "item_kind",
        "item_confidence",
        "note_evidence",
        "entities",
        "mechanics",
        "facts",
        "links",
        "repositories",
        "needs_media",
        "described",
        "visuals",
    }
    assert item["platform"] == "tiktok"
    assert item["kind"] == "video"
    assert {entry["title"] for entry in payload["items"]} == {"Первый ролик", "Второй ролик"}
    assert {entry["display_title"] for entry in payload["items"]} == {
        "Первый ролик",
        "Второй ролик",
    }
    assert {entry["media_state"] for entry in payload["items"]} == {"complete", "partial"}
    assert item["collector"] == {
        "actor_kind": "tool",
        "actor_id": "yt-dlp",
        "method": "download",
        "version": "2026.1",
    }
    assert item["artifacts"][0]["uri"].startswith("file://")
    image_item = next(entry for entry in payload["items"] if entry["artifacts"][0]["is_image"])
    assert image_item["artifacts"][0]["is_video"] is False
    assert item["stats"] == {}
    assert item["derived"] == {"count": 0, "kinds": [], "has_text": False, "excerpts": []}
    assert item["annotation"] == {
        "my_title": None,
        "why_saved": None,
        "status": None,
        "note_preview": None,
    }

    partial = next(entry for entry in payload["items"] if entry["status"] == "partial")
    assert partial["limitations"] == ["video stream unavailable"]
    assert partial["media_state"] == "partial"
    complete = next(entry for entry in payload["items"] if entry["status"] == "complete")
    assert complete["media_state"] == "complete"


def test_ui_view_escapes_script_breakout(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    hostile = "</script><script>alert(1)</script>"
    add_packet(archive, "1", hostile)

    build_projection(archive, tmp_path).rebuild()

    html = read_page(tmp_path)
    assert "</script><script>alert(1)" not in html
    payload = extract_payload(html)
    assert payload["items"][0]["title"] == hostile
    assert payload["items"][0]["display_title"] == hostile


def test_ui_view_limit_caps_items(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Первый ролик")
    add_packet(archive, "2", "Второй ролик")

    assert build_projection(archive, tmp_path, limit=1).rebuild() == 1
    assert extract_payload(read_page(tmp_path))["counts"]["sources"] == 1


def test_ui_view_display_title_fallback_chain(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    long_line = "word " * 30
    add_packet(archive, "1", None, saved={"desc": "first line\nsecond line", "author": "a"})
    add_packet(archive, "2", None, saved={"author": "b"})
    add_packet(archive, "42", None)
    add_packet(archive, "5", None, saved={"desc": long_line})

    build_projection(archive, tmp_path).rebuild()
    payload = extract_payload(read_page(tmp_path))
    by_id = {entry["external_id"]: entry for entry in payload["items"]}

    assert by_id["1"]["display_title"] == "first line"
    assert by_id["1"]["snippet"] == "second line"
    assert by_id["2"]["display_title"] == "@b"
    assert by_id["42"]["display_title"] == "video 42"
    long_title = by_id["5"]["display_title"]
    assert len(long_title) <= 81
    assert len(long_title) < len(long_line.strip())


def test_ui_view_media_states(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Комплект")
    add_packet(
        archive,
        "2",
        "Метаданные",
        status=CaptureStatus.PARTIAL,
        limitations=("media capture was not requested",),
    )
    add_packet(
        archive,
        "3",
        "Частичный",
        status=CaptureStatus.PARTIAL,
        limitations=("download failed",),
    )

    build_projection(archive, tmp_path).rebuild()
    payload = extract_payload(read_page(tmp_path))
    by_title = {entry["title"]: entry for entry in payload["items"]}

    assert by_title["Комплект"]["media_state"] == "complete"
    assert by_title["Метаданные"]["media_state"] == "metadata_only"
    assert by_title["Частичный"]["media_state"] == "partial"
    assert by_title["Метаданные"]["status"] == "partial"


def test_ui_view_merges_annotations(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    ideas = tmp_path / "ideas"
    annotated_id = add_packet(archive, "1", "Заголовок")
    scaffolded_id = add_packet(archive, "2", "Заголовок два")
    add_packet(archive, "3", "Без заметки")
    notes = FileSystemHumanNoteStore(ideas)
    annotated_note = (
        "---\n"
        "status: keep\n"
        f"source_id: {annotated_id}\n"
        "my_title: Моё имя\n"
        "why_saved: для диплома\n"
        "---\n"
        "\n"
        "## Заметки\n"
        "\n"
        "свои мысли\n"
    )
    assert notes.create_if_absent(f"{annotated_id}.md", annotated_note)
    scaffolded_note = (
        f"---\nstatus: inbox\nsource_id: {scaffolded_id}\ntitle: Заголовок два\n---\n\n## Заметки\n"
    )
    assert notes.create_if_absent(f"{scaffolded_id}.md", scaffolded_note)

    build_projection(archive, tmp_path, notes=notes).rebuild()
    payload = extract_payload(read_page(tmp_path))
    by_source = {entry["source_id"]: entry for entry in payload["items"]}

    annotated = by_source[annotated_id]
    assert annotated["annotation"] == {
        "my_title": "Моё имя",
        "why_saved": "для диплома",
        "status": "keep",
        "note_preview": "свои мысли",
    }
    assert annotated["display_title"] == "Моё имя"

    scaffolded = by_source[scaffolded_id]
    assert scaffolded["annotation"]["status"] == "inbox"
    assert scaffolded["annotation"]["my_title"] is None
    assert scaffolded["annotation"]["note_preview"] is None

    unannotated = next(entry for entry in payload["items"] if entry["title"] == "Без заметки")
    assert unannotated["annotation"] == {
        "my_title": None,
        "why_saved": None,
        "status": None,
        "note_preview": None,
    }


def test_ui_view_hashtag_only_title_falls_back(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", None, saved={"desc": "#meme", "author": "someone"})

    build_projection(archive, tmp_path).rebuild()
    item = extract_payload(read_page(tmp_path))["items"][0]

    assert item["display_title"] == "@someone"
    assert item["hashtags"] == ["meme"]
    assert item["snippet"] is None


def test_ui_view_marker_matches_collection_initial(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()
    item = extract_payload(read_page(tmp_path))["items"][0]

    assert item["marker"] == item["collections"][0][:1].upper()


def test_ui_view_embeds_registry_queue(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")
    derived = tmp_path / "derived"
    write_registry(derived)

    build_projection(archive, tmp_path, registry=queue_builder(derived)).rebuild()
    payload = extract_payload(read_page(tmp_path))
    registry = payload["registry"]
    assert isinstance(registry, dict)
    assert set(registry) == {"snapshot_id", "generated_at", "projects", "hidden_by_fit"}
    assert registry["snapshot_id"].startswith("snap_")
    assert registry["generated_at"] == NOW.isoformat()

    projects = registry["projects"]
    assert isinstance(projects, list) and len(projects) == 1
    project = projects[0]
    assert set(project) == {"project_id", "name", "candidates"}
    assert project["project_id"] == "sourcefolio"
    assert project["name"] == "Sourcefolio"

    candidates = project["candidates"]
    assert isinstance(candidates, list) and len(candidates) == 1
    candidate = candidates[0]
    assert set(candidate) == {
        "candidate_id",
        "title",
        "kind",
        "key",
        "fit",
        "mention_count",
        "source_count",
        "score",
        "status",
        "outcome",
        "outcome_at",
        "stale",
        "mentions",
        "reason",
    }
    assert candidate["title"] == "Alpha Tool"
    assert candidate["kind"] == "tool"
    assert candidate["key"] == "tool/alpha"
    assert candidate["fit"] == "high"
    assert candidate["mention_count"] == 1
    assert candidate["source_count"] == 1
    assert candidate["score"] == 5
    assert candidate["status"] == "inbox"
    assert candidate["outcome"] is None
    assert candidate["outcome_at"] is None

    mentions = candidate["mentions"]
    assert isinstance(mentions, list) and len(mentions) == 1
    mention = mentions[0]
    assert set(mention) == {
        "source_id",
        "capture_id",
        "url",
        "title",
        "quote",
        "field",
        "fit",
    }
    assert mention["quote"] == REGISTRY_QUOTE
    assert mention["url"] == "https://example.com/alpha"
    assert mention["title"] == "Alpha source"
    assert mention["field"] == "description"
    assert mention["fit"] == "high"


def test_ui_view_omits_registry_without_builder(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()

    assert "registry" not in extract_payload(read_page(tmp_path))


def test_ui_view_has_view_switch_and_projects_container(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()
    html = read_page(tmp_path)

    assert html.count('id="view-archive"') == 1
    assert 'id="view-projects"' in html
    assert 'id="p-grid"' in html
    assert 'id="p-project"' in html
    assert 'data-view="archive"' in html
    assert 'data-view="projects"' in html
    assert ">Архив</button>" in html
    assert ">Проекты</button>" in html
    assert html.index('id="view-archive"') < html.index('id="view-projects"')


def test_ui_view_has_search_workbench(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()
    html = read_page(tmp_path)

    assert 'id="view-search"' in html
    assert 'data-view="search"' in html
    assert ">Поиск</button>" in html
    assert 'id="s-query"' in html
    assert 'id="s-collection"' in html
    assert 'id="s-kind"' in html
    assert 'id="s-status"' in html
    assert 'id="s-ask"' in html
    assert 'id="ask-panel"' in html
    assert 'id="s-results"' in html
    assert "/api/search" in html
    assert "/api/ask" in html
    assert "/api/query-event" in html
    assert "retrieval only · без LLM-синтеза" in html
    assert "agent inference · grounded synthesis" in html
    assert "Ничего не найдено в архиве" in html


def test_ui_view_has_decision_fields(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()
    html = read_page(tmp_path)

    assert "approver-input" in html
    assert "rationale-input" in html
    assert "outcome-input" in html


def test_ui_view_projects_view_keeps_archive_and_registry_payload(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")
    derived = tmp_path / "derived"
    write_registry(derived)

    build_projection(archive, tmp_path, registry=queue_builder(derived)).rebuild()
    html = read_page(tmp_path)

    assert 'id="view-archive"' in html
    assert 'id="view-projects"' in html
    assert 'id="p-grid"' in html
    registry = extract_payload(html)["registry"]
    candidate = registry["projects"][0]["candidates"][0]
    assert candidate["candidate_id"].startswith("cand_")
    assert set(candidate) == {
        "candidate_id",
        "title",
        "kind",
        "key",
        "fit",
        "mention_count",
        "source_count",
        "score",
        "status",
        "outcome",
        "outcome_at",
        "stale",
        "mentions",
        "reason",
    }


def test_ui_view_surfaces_item_note(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик про агентов")
    packet = next(FileSystemSourcePacketRepository(archive).iter_packets())
    projection = build_projection(archive, tmp_path, item_notes=FakeNoteStore(_note_for(packet)))

    projection.rebuild()
    html = read_page(tmp_path)
    item = extract_payload(html)["items"][0]

    assert item["described"] is True
    assert item["summary"] == "Разбор ролика про агентов"
    assert item["topics"] == ["agents", "llm"]
    assert item["item_kind"] == "tool"
    assert item["item_confidence"] == "high"
    assert "Суть" in html
    assert "Что взять" in html


def test_ui_view_marks_undescribed_items(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик без описания")
    projection = build_projection(archive, tmp_path, item_notes=FakeNoteStore(None))

    projection.rebuild()
    item = extract_payload(read_page(tmp_path))["items"][0]

    assert item["described"] is False
    assert item["summary"] is None
    assert item["topics"] == []


def test_ui_view_css_uses_only_theme_tokens(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")
    build_projection(archive, tmp_path).rebuild()
    html = read_page(tmp_path)

    style = html[html.index("<style>") + 7 : html.index("</style>")]
    root_end = style.index("}") + 1
    body = style[root_end:]

    literals = re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", body)
    assert literals == []
    assert "__UI_THEME__" not in html
    assert ":root {" in style


@dataclass(frozen=True)
class _FakeMatch:
    project_id: str
    fit: str
    feature: str
    why: str
    signal: str


@dataclass(frozen=True)
class _FakeClassification:
    source_id: str
    matches: tuple[_FakeMatch, ...]


class _FakeClassificationReader:
    def __init__(self, mapping: dict[str, tuple[_FakeMatch, ...]]) -> None:
        self._mapping = mapping

    def for_source(self, source_id: str) -> _FakeClassification:
        return _FakeClassification(source_id, self._mapping.get(source_id, ()))

    def source_ids_for_project(self, project_id: str, *, min_fit: str = "low") -> frozenset[str]:
        return frozenset(
            source_id
            for source_id, matches in self._mapping.items()
            if any(match.project_id == project_id for match in matches)
        )


@dataclass(frozen=True)
class _FakeAspectHit:
    tag: str
    confidence: str


@dataclass(frozen=True)
class _FakeSourceAspects:
    source_id: str
    hits: tuple[_FakeAspectHit, ...]


class _FakeAspectReader:
    def __init__(self, mapping: dict[str, tuple[_FakeAspectHit, ...]]) -> None:
        self._mapping = mapping

    def for_source(self, source_id: str) -> _FakeSourceAspects:
        return _FakeSourceAspects(source_id, self._mapping.get(source_id, ()))

    def source_ids_for_aspect(self, tag: str, *, min_confidence: str = "low") -> frozenset[str]:
        return frozenset(
            source_id
            for source_id, hits in self._mapping.items()
            if any(hit.tag == tag for hit in hits)
        )


def aspect_projection(archive: Path, tmp_path: Path, source_id: str) -> UiViewProjection:
    reader = _FakeAspectReader(
        {
            source_id: (
                _FakeAspectHit(tag="ui-effects", confidence="high"),
                _FakeAspectHit(tag="ux-design", confidence="medium"),
            )
        }
    )
    return build_projection(
        archive,
        tmp_path,
        aspect_reader=reader,
        aspect_tags=("ui-effects", "ux-design", "llm-feature"),
    )


def classified_projection(archive: Path, tmp_path: Path, source_id: str) -> UiViewProjection:
    reader = _FakeClassificationReader(
        {
            source_id: (
                _FakeMatch(
                    project_id="alpha",
                    fit="high",
                    feature="evidence-pack",
                    why="источник про сборку пакетов",
                    signal="llm+collection",
                ),
                _FakeMatch(
                    project_id="beta",
                    fit="low",
                    feature="search",
                    why="слабое совпадение",
                    signal="collection",
                ),
            )
        }
    )
    return build_projection(
        archive,
        tmp_path,
        classification=reader,
        projects={"alpha": "Alpha Project", "beta": "Beta Project"},
    )


def test_ui_view_embeds_project_classification(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    source_id = add_packet(archive, "1", "Ролик")

    classified_projection(archive, tmp_path, source_id).rebuild()
    payload = extract_payload(read_page(tmp_path))

    projects = payload["projects"]
    assert projects == [
        {"project_id": "alpha", "name": "Alpha Project"},
        {"project_id": "beta", "name": "Beta Project"},
    ]
    item = payload["items"][0]
    matches = item["projects"]
    assert isinstance(matches, list) and len(matches) == 2
    first = matches[0]
    assert first == {
        "project_id": "alpha",
        "name": "Alpha Project",
        "fit": "high",
        "feature": "evidence-pack",
        "why": "источник про сборку пакетов",
        "signal": "llm+collection",
    }
    assert matches[1]["fit"] == "low"
    assert matches[1]["signal"] == "collection"


def test_ui_view_embeds_aspect_classification(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    source_id = add_packet(archive, "1", "Ролик")

    aspect_projection(archive, tmp_path, source_id).rebuild()
    payload = extract_payload(read_page(tmp_path))

    assert payload["aspects"] == [
        {"tag": "ui-effects"},
        {"tag": "ux-design"},
        {"tag": "llm-feature"},
    ]
    assert payload["items"][0]["aspects"] == [
        {"tag": "ui-effects", "confidence": "high"},
        {"tag": "ux-design", "confidence": "medium"},
    ]


def test_ui_view_omits_aspects_without_reader(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()
    payload = extract_payload(read_page(tmp_path))

    assert "aspects" not in payload
    assert "aspects" not in payload["items"][0]


def test_ui_view_has_aspect_filter_controls(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    source_id = add_packet(archive, "1", "Ролик")

    aspect_projection(archive, tmp_path, source_id).rebuild()
    html = read_page(tmp_path)

    assert 'id="f-aspect"' in html
    assert 'id="s-aspect"' in html
    assert 'id="f-aspect-wrap"' in html
    assert 'id="s-aspect-wrap"' in html
    assert ".abadges" in html
    assert ".afit.high" in html
    assert "aspectBadges" in html
    assert "buildAspectFilters" in html
    assert "itemAspects" in html


def test_ui_view_omits_projects_without_classification(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()
    payload = extract_payload(read_page(tmp_path))

    assert "projects" not in payload
    assert "projects" not in payload["items"][0]


def test_ui_view_has_project_filter_controls(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    source_id = add_packet(archive, "1", "Ролик")

    classified_projection(archive, tmp_path, source_id).rebuild()
    html = read_page(tmp_path)

    assert 'id="f-project"' in html
    assert 'id="s-project"' in html
    assert 'id="f-project-wrap"' in html
    assert 'id="s-project-wrap"' in html
    assert 'id="p-sources"' in html
    assert 'id="p-sources-head"' in html
    assert ".pbadges" in html
    assert "projectBadges" in html
    assert "buildClassificationFilters" in html
    assert "renderProjectSources" in html
    assert "buildProjectSourceCard" in html
    assert ".pfit.low" in html


def test_ui_view_has_outcome_panel(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()
    html = read_page(tmp_path)

    assert "/api/outcome" in html
    assert "/api/outcome-check?source_id=" in html
    assert "postOutcome" in html
    assert "loadOutcome" in html
    assert "normalizeOutcomePayload" in html
    assert "payload.records[0]" in html
    assert "outcomeStatusText" in html
    assert "var value = parseInt(star.getAttribute('data-value'), 10);" in html
    assert "buildOutcomeSection" in html
    assert "Посмотрел" in html
    assert "Бросил" in html
    assert ".ostar" in html
    assert "data-kind" in html
    assert "watched" in html
    assert "abandoned" in html
    assert "уже записано ранее" in html


def test_ui_view_search_results_dedupe_numeric_titles_and_navigation(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()
    html = read_page(tmp_path)

    assert "function dedupeSearchResults" in html
    assert "function displaySearchTitle" in html
    assert "function isNumericIdTitle" in html
    assert "state.searchIds = results.map" in html
    assert "openDrawer(item.source_id, ids, origin || null);" in html
    assert "results.length + ' источников · '" in html
    assert "item.description" in html
    assert "item.author" in html
    assert "'Источник ' + shortId" in html


def test_ui_view_hides_archive_filter_on_search_and_focuses_query(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()
    html = read_page(tmp_path)

    assert 'id="archive-search"' in html
    assert "archiveSearch.hidden = state.view !== 'archive';" in html
    assert "if (state.view === 'search') { sQuery.focus(); }" in html


def test_ui_view_drawer_has_sticky_actions_and_focus_management(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()
    html = read_page(tmp_path)

    assert ".sticky-actions" in html
    assert "position: sticky; top: 0" in html
    assert "buildStickyActions" in html
    assert "appendTriageButtons(triage, item);" in html
    assert "appendOutcomeStars(outcome, item);" in html
    assert "клавиши 1-4: оставить / не нужно / разобрано / инбокс" in html
    assert "setBackgroundInert" in html
    assert "restoreTriggerFocus" in html
    assert "state.navIds" in html
    assert "count.textContent = (state.index + 1) + ' / ' + state.navIds.length;" in html
    assert html.index("if (e.key === 'Escape')") < html.index(
        "if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT')"
    )


def test_ui_view_projects_tabs_and_chunked_rendering(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1", "Ролик")

    build_projection(archive, tmp_path).rebuild()
    html = read_page(tmp_path)

    assert 'id="p-tab-candidates"' in html
    assert 'id="p-tab-sources"' in html
    assert 'id="p-candidates-more"' in html
    assert 'id="p-sources-more"' in html
    assert "var CHUNK = 60;" in html
    assert "function syncProjectTabs" in html
    assert "entries.slice(0, state.projectSourcesShown)" in html
    assert "var slice = items.slice(0, state.shown);" in html
    assert "if (items.length > state.shown)" in html
