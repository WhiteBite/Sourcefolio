from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from typing import Literal

from pydantic import Field, JsonValue

from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.application.obsidian_views import ObsidianOverviewProjection
from sourcefolio.application.ports import ArtifactLocator, ArtifactStore, SourcePacketRepository
from sourcefolio.application.projection_ports import ProjectionStore
from sourcefolio.application.source_cards import SourceCardProjection
from sourcefolio.domain.common import ContractModel, NonEmptyStr, Provenance, UtcDateTime
from sourcefolio.domain.source import (
    ArtifactRole,
    CaptureStatus,
    CollectionMembership,
    SourceIdentity,
)

DEFAULT_MANIFEST_PATH = Path("examples/manual-capture/manifest.json")
DEFAULT_DEMO_DIR = Path("data/quickstart-demo")


class DemoArtifactManifest(ContractModel):
    path: NonEmptyStr
    role: ArtifactRole
    media_type: NonEmptyStr
    original_filename: str | None = None


class DemoCaptureManifest(ContractModel):
    schema_version: Literal["capture-manifest/v1"]
    source: SourceIdentity
    captured_at: UtcDateTime
    collector: Provenance
    artifacts: tuple[DemoArtifactManifest, ...] = Field(min_length=1)
    status: CaptureStatus = CaptureStatus.COMPLETE
    title: str | None = None
    collections: tuple[CollectionMembership, ...] = ()
    limitations: tuple[str, ...] = ()
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class QuickstartStep(ContractModel):
    label: NonEmptyStr
    command: NonEmptyStr


class QuickstartResult(ContractModel):
    schema_version: Literal["quickstart-result/v1"] = "quickstart-result/v1"
    demo_dir: NonEmptyStr
    archive_dir: NonEmptyStr
    derived_dir: NonEmptyStr
    vault_dir: NonEmptyStr
    source_id: NonEmptyStr
    capture_id: NonEmptyStr
    capture_created: bool
    source_card_documents: int
    overview_documents: int
    next_steps: tuple[QuickstartStep, ...]


def resolve_default_manifest() -> Path:
    if DEFAULT_MANIFEST_PATH.is_file():
        return DEFAULT_MANIFEST_PATH
    repo_root = Path(__file__).resolve().parents[3]
    candidate = repo_root / DEFAULT_MANIFEST_PATH
    if candidate.is_file():
        return candidate
    return DEFAULT_MANIFEST_PATH


def load_demo_manifest(manifest_path: Path) -> DemoCaptureManifest:
    if not manifest_path.is_file():
        raise ValueError(f"demo manifest not found: {manifest_path}")
    try:
        raw = manifest_path.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read demo manifest: {manifest_path}") from exc
    return DemoCaptureManifest.model_validate_json(raw)


def _quote(value: str) -> str:
    if value and all(character not in value for character in ' \t"'):
        return value
    return '"' + value.replace('"', '\\"') + '"'


def shell_command(arguments: tuple[str, ...] | list[str]) -> str:
    return " ".join(_quote(argument) for argument in arguments)


def build_next_steps(
    *,
    archive_dir: Path,
    derived_dir: Path,
    vault_dir: Path,
) -> tuple[QuickstartStep, ...]:
    search_argv = (
        "sourcefolio",
        "search",
        "нейронки",
        "--archive-dir",
        str(archive_dir),
        "--derived-dir",
        str(derived_dir),
    )
    serve_argv = (
        "sourcefolio",
        "serve",
        "--archive-dir",
        str(archive_dir),
        "--derived-dir",
        str(derived_dir),
        "--vault",
        str(vault_dir),
        "--open",
    )
    project_argv = (
        "sourcefolio",
        "project-obsidian",
        "--archive-dir",
        str(archive_dir),
        "--derived-dir",
        str(derived_dir),
        "--vault",
        str(vault_dir),
    )
    return (
        QuickstartStep(
            label="Поиск по архиву из командной строки",
            command=shell_command(search_argv),
        ),
        QuickstartStep(
            label="Локальный браузер архива и triage-запись",
            command=shell_command(serve_argv),
        ),
        QuickstartStep(
            label="Пересобрать Obsidian-проекцию после новых captures",
            command=shell_command(project_argv),
        ),
    )


def run_quickstart(
    *,
    demo_dir: Path,
    artifacts: ArtifactStore,
    artifacts_locator: ArtifactLocator,
    packets: SourcePacketRepository,
    store: ProjectionStore,
    manifest_path: Path | None = None,
) -> QuickstartResult:
    demo_root = demo_dir.resolve()
    archive_dir = demo_root / "archive"
    derived_dir = demo_root / "derived"
    vault_dir = demo_root / "vault"
    resolved_manifest = resolve_default_manifest() if manifest_path is None else manifest_path
    manifest = load_demo_manifest(resolved_manifest)
    manifest_root = resolved_manifest.resolve().parent

    with ExitStack() as stack:
        payloads: list[ArtifactPayload] = []
        for artifact in manifest.artifacts:
            artifact_path = (manifest_root / artifact.path).resolve()
            stream = stack.enter_context(artifact_path.open("rb"))
            payloads.append(
                ArtifactPayload(
                    role=artifact.role,
                    media_type=artifact.media_type,
                    stream=stream,
                    original_filename=artifact.original_filename or artifact_path.name,
                )
            )
        result = ArchiveCapture(artifacts=artifacts, packets=packets).handle(
            ArchiveCaptureCommand(
                source=manifest.source,
                captured_at=manifest.captured_at,
                collector=manifest.collector,
                artifacts=tuple(payloads),
                status=manifest.status,
                title=manifest.title,
                collections=manifest.collections,
                limitations=manifest.limitations,
                metadata=dict(manifest.metadata),
            )
        )

    source_card_documents = SourceCardProjection(
        packets=packets,
        artifacts=artifacts_locator,
        store=store,
    ).rebuild()
    overview_documents = ObsidianOverviewProjection(
        packets=packets,
        store=store,
    ).rebuild()

    return QuickstartResult(
        demo_dir=str(demo_root),
        archive_dir=str(archive_dir),
        derived_dir=str(derived_dir),
        vault_dir=str(vault_dir),
        source_id=result.packet.source_id,
        capture_id=result.packet.capture_id,
        capture_created=result.created,
        source_card_documents=source_card_documents,
        overview_documents=overview_documents,
        next_steps=build_next_steps(
            archive_dir=archive_dir,
            derived_dir=derived_dir,
            vault_dir=vault_dir,
        ),
    )
