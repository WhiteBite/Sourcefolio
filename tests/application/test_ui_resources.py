from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemSourcePacketRepository,
)
from sourcefolio.adapters.filesystem.projections import FileSystemProjectionStore
from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.application.ui_view import UiViewProjection
from sourcefolio.domain.common import ActorKind, Provenance
from sourcefolio.domain.source import (
    ArtifactRole,
    CollectionMembership,
    SourceIdentity,
    SourceKind,
)

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
DATA_MARKER = '<script id="sourcefolio-data" type="application/json">'


@dataclass(frozen=True)
class FakeResourceRecord:
    key: str
    kind: str
    name: str
    url: str | None
    url_source: str | None
    one_liner: str
    confidence: str | None
    mention_count: int
    project_id: str
    title: str
    source_ids: tuple[str, ...]


class FakeResourceReader:
    def __init__(self, records: tuple[FakeResourceRecord, ...], enriched: bool) -> None:
        self._records = records
        self._enriched = enriched

    @property
    def has_enrichment(self) -> bool:
        return self._enriched

    def all_resources(self) -> tuple[FakeResourceRecord, ...]:
        return self._records


def add_packet(root: Path, external_id: str) -> str:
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
            collector=Provenance(actor_kind=ActorKind.TOOL, actor_id="test", method="test"),
            collections=(CollectionMembership(name="Нейронки"),),
            artifacts=(
                ArtifactPayload(
                    role=ArtifactRole.CAPTION_TEXT,
                    media_type="text/plain",
                    stream=BytesIO(b"caption"),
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
    resource_reader: object | None = None,
    projects: dict[str, str] | None = None,
) -> UiViewProjection:
    return UiViewProjection(
        packets=FileSystemSourcePacketRepository(archive),
        artifacts=FileSystemArtifactStore(archive),
        store=FileSystemProjectionStore(tmp_path / "vault" / "_generated" / "sourcefolio"),
        resource_reader=resource_reader,  # type: ignore[arg-type]
        projects=projects,
    )


def read_page(tmp_path: Path) -> str:
    return (tmp_path / "vault" / "_generated" / "sourcefolio" / "ui" / "index.html").read_text(
        encoding="utf-8"
    )


def sample_record(source_id: str) -> FakeResourceRecord:
    return FakeResourceRecord(
        key="alpha-tool",
        kind="tool",
        name="Alpha",
        url="https://alpha.example.com",
        url_source="llm",
        one_liner="инструмент альфа",
        confidence="high",
        mention_count=2,
        project_id="sourcefolio",
        title="Alpha",
        source_ids=(source_id,),
    )


def test_ui_view_embeds_resources_payload(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    source_id = add_packet(archive, "1")
    reader = FakeResourceReader((sample_record(source_id),), enriched=True)

    build_projection(
        archive, tmp_path, resource_reader=reader, projects={"sourcefolio": "Sourcefolio"}
    ).rebuild()
    payload = extract_payload(read_page(tmp_path))

    resources = payload["resources"]
    assert resources["enriched"] is True
    assert len(resources["items"]) == 1
    item = resources["items"][0]
    assert item["key"] == "alpha-tool"
    assert item["name"] == "Alpha"
    assert item["url"] == "https://alpha.example.com"
    assert item["url_source"] == "llm"
    assert item["one_liner"] == "инструмент альфа"
    assert item["mention_count"] == 2
    assert item["project_name"] == "Sourcefolio"
    assert item["source_ids"] == [source_id]


def test_ui_view_omits_resources_without_reader(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1")

    build_projection(archive, tmp_path).rebuild()

    assert "resources" not in extract_payload(read_page(tmp_path))


def test_ui_view_has_resources_tab_and_view(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    add_packet(archive, "1")

    build_projection(archive, tmp_path).rebuild()
    html = read_page(tmp_path)

    assert 'id="view-resources"' in html
    assert 'data-view="resources"' in html
    assert ">Ресурсы</button>" in html
    assert 'id="r-grid"' in html
    assert 'id="r-kind"' in html
    assert 'id="r-linked"' in html
    assert 'id="r-q"' in html
    assert 'id="r-more"' in html
    assert "Ресурсы ещё не обогащены" in html
    assert "sourcefolio resource-enrich" in html
    assert "renderResources" in html
    assert "openDrawer(sourceId, null, button)" in html
    assert html.index('data-view="projects"') < html.index('data-view="resources"')


def test_ui_view_resources_empty_state_when_not_enriched(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    source_id = add_packet(archive, "1")
    reader = FakeResourceReader((), enriched=False)

    build_projection(archive, tmp_path, resource_reader=reader).rebuild()
    payload = extract_payload(read_page(tmp_path))

    assert payload["resources"]["enriched"] is False
    assert payload["resources"]["items"] == []
    assert source_id is not None
