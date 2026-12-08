from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import sys
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, redirect_stdout
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, JsonValue, ValidationError

from sourcefolio.adapters.asr import FasterWhisperConfig, FasterWhisperTranscriber
from sourcefolio.adapters.doctor_probe import (
    FileSystemEnvironmentProbe,
    SubprocessToolProbe,
)
from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemAspectFitIndex,
    FileSystemHumanNoteStore,
    FileSystemProjectFitIndex,
    FileSystemRegistryRouteStore,
    FileSystemRegistrySnapshotStore,
    FileSystemRepoReader,
    FileSystemResourceEnrichmentIndex,
    FileSystemSourcePacketRepository,
)
from sourcefolio.adapters.filesystem.atomic import ImmutableStoreConflict, write_immutable_bytes
from sourcefolio.adapters.filesystem.extractions import FileSystemExtractionRepository
from sourcefolio.adapters.filesystem.item_notes import FileSystemItemNoteStore
from sourcefolio.adapters.filesystem.llm_cache import FileSystemLlmCache
from sourcefolio.adapters.filesystem.projections import FileSystemProjectionStore
from sourcefolio.adapters.filesystem.visual_notes import FileSystemVisualNoteStore
from sourcefolio.adapters.github import GitHubRepoClient, GitHubRepoConfig
from sourcefolio.adapters.llm import OpenAIChatClient, OpenAIChatConfig
from sourcefolio.adapters.llm.openai_vision import OpenAIVisionClient, OpenAIVisionConfig
from sourcefolio.adapters.media import FfmpegFrameConfig, FfmpegFrameExtractor
from sourcefolio.adapters.metadata_only import MetadataOnlyCaptureAdapter
from sourcefolio.adapters.ocr.tesseract import TesseractConfig, TesseractOcrAdapter
from sourcefolio.adapters.sqlite import SQLiteCaptureState
from sourcefolio.adapters.tiktok import CollectionCaptureParser, TikTokExportParser
from sourcefolio.adapters.tiktok.collections import CollectionCaptureDocument
from sourcefolio.adapters.tiktok.export import ExportParseResult
from sourcefolio.adapters.tiktok.gallery_dl import (
    GalleryDlConfig,
    GalleryDlTikTokSlidesAdapter,
)
from sourcefolio.adapters.tiktok.slides_images import (
    GalleryDlImageResolver,
    GalleryDlImageResolverConfig,
    SlidesImageConfig,
    SlidesImageFetcher,
)
from sourcefolio.adapters.tiktok.yt_dlp import YtDlpConfig, YtDlpTikTokAdapter
from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.ask import AskQuery, AskRunner, ask_to_dict, render_ask_note
from sourcefolio.application.aspect_classification import AspectReader
from sourcefolio.application.aspect_fit import (
    ASPECT_TAGS,
    AspectFitQuery,
    AspectFitRunner,
)
from sourcefolio.application.aspect_fit import parse_index as parse_aspect_index
from sourcefolio.application.audit import ArchiveAudit
from sourcefolio.application.candidate_notes import (
    CandidateDecisionReader,
    CandidateDecisionWriter,
)
from sourcefolio.application.capture_batch import CaptureBatchRunner
from sourcefolio.application.capture_ports import CaptureAdapter
from sourcefolio.application.capture_report import (
    CaptureReportBuilder,
    render_capture_report_markdown,
)
from sourcefolio.application.capture_types import BatchItemStatus, RetryPolicy
from sourcefolio.application.classification import ClassificationReader
from sourcefolio.application.collection_index import CollectionIndexProjection
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.application.context_brief import (
    ContextBriefBuilder,
    ContextBriefProjection,
    render_json,
    render_markdown,
)
from sourcefolio.application.cover_backfill import (
    CoverBackfillQuery,
    CoverBackfillRunner,
)
from sourcefolio.application.dashboards import TriageDashboardProjection
from sourcefolio.application.decisions import (
    DecisionDraft,
    DecisionIndexProjection,
    DecisionScaffolder,
    DecisionSearch,
)
from sourcefolio.application.dedup import (
    DedupDetector,
    MergeDraft,
    MergeLog,
    MergeRecorder,
)
from sourcefolio.application.doctor import (
    Doctor,
    doctor_to_dict,
    render_doctor_markdown,
)
from sourcefolio.application.evidence_pack import (
    EvidencePackBuilder,
    EvidencePackDocument,
    evidence_pack_to_dict,
    render_evidence_pack_markdown,
)
from sourcefolio.application.evidence_pack_integrity import (
    EvidencePackIntegrityReport,
    EvidencePackVerifier,
)
from sourcefolio.application.frames_ocr import FramesOcrQuery, FramesOcrRunner
from sourcefolio.application.frontmatter import note_body
from sourcefolio.application.item_note import ItemNoteQuery, ItemNoteRunner
from sourcefolio.application.knowledge_graph import KnowledgeGraphProjection
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.llm_catalog import LlmCatalogQuery, LlmCatalogRunner
from sourcefolio.application.llm_ports import ChatClient
from sourcefolio.application.note import NoteSetter, NoteWriter
from sourcefolio.application.obsidian_views import ObsidianOverviewProjection
from sourcefolio.application.ocr_backlog import OcrBacklogQuery, OcrBacklogRunner
from sourcefolio.application.ocr_backlog_report import (
    OcrBacklogReportDocument,
    build_ocr_backlog_report,
)
from sourcefolio.application.ocr_evaluation import (
    OcrEvaluationReport,
    OcrEvaluationSet,
    OcrEvaluator,
)
from sourcefolio.application.outcomes import (
    OutcomeDraft,
    OutcomeKind,
    OutcomeLog,
    OutcomeScaffolder,
)
from sourcefolio.application.profile_draft import ProfileDrafter, ProfileDraftResult
from sourcefolio.application.project_fit import (
    Project,
    ProjectFitQuery,
    ProjectFitRunner,
    parse_index,
    parse_projects,
)
from sourcefolio.application.project_profiles import ProjectProfileScaffolder
from sourcefolio.application.query_log import QueryLog
from sourcefolio.application.quickstart import DEFAULT_DEMO_DIR, run_quickstart
from sourcefolio.application.registry_build import RegistryBuilder, RegistryBuildQuery
from sourcefolio.application.registry_extract import (
    RegistryExtractor,
    RegistryExtractQuery,
    report_to_dict,
)
from sourcefolio.application.registry_queue import RegistryQueueBuilder
from sourcefolio.application.registry_views import RegistryViewProjection
from sourcefolio.application.repo_catalog import RepoCatalogQuery, RepoCatalogRunner
from sourcefolio.application.repo_nodes import RepoNodeProjection
from sourcefolio.application.resource_enrichment import (
    ResourceEnrichmentQuery,
    ResourceEnrichmentRunner,
)
from sourcefolio.application.resource_enrichment import (
    parse_index as parse_resource_index,
)
from sourcefolio.application.resource_library import ResourceReader, resource_record_view
from sourcefolio.application.schedule import install_schedule, uninstall_schedule
from sourcefolio.application.search import SearchIndexBuilder
from sourcefolio.application.search_evaluation import SearchEvaluationSet, SearchEvaluator
from sourcefolio.application.slides_fetch import FetchSlidesQuery, FetchSlidesRunner
from sourcefolio.application.source_cards import SourceCardProjection
from sourcefolio.application.tag_index import TagIndexProjection
from sourcefolio.application.transcribe import TranscribeQuery, TranscribeRunner
from sourcefolio.application.triage import IdeaScaffolder
from sourcefolio.application.ui_serve import UiHttpServer
from sourcefolio.application.ui_view import UiViewProjection, registry_view
from sourcefolio.application.visual_note import (
    VisualNoteQuery,
    VisualNoteRunner,
)
from sourcefolio.application.visual_note import (
    report_to_dict as visual_note_to_dict,
)
from sourcefolio.domain.capture import CaptureTask
from sourcefolio.domain.common import ContractModel, Provenance, UtcDateTime
from sourcefolio.domain.evidence import EvidenceItem
from sourcefolio.domain.extraction import ExtractionRecord
from sourcefolio.domain.registry import (
    Candidate,
    CandidateDecision,
    CandidateKind,
    DecisionStatus,
    FitLevel,
    RegistryRoute,
    RegistrySnapshot,
)
from sourcefolio.domain.source import (
    ArtifactRole,
    CaptureStatus,
    CollectionMembership,
    SourceIdentity,
    SourceKind,
    SourcePacket,
)
from sourcefolio.domain.visual import VisualNote


class ArtifactManifest(ContractModel):
    path: str
    role: ArtifactRole
    media_type: str
    original_filename: str | None = None


class CaptureManifest(ContractModel):
    """Local manual-import input; artifact paths are not part of SourcePacket."""

    schema_version: Literal["capture-manifest/v1"]
    source: SourceIdentity
    captured_at: UtcDateTime
    collector: Provenance
    artifacts: tuple[ArtifactManifest, ...] = Field(min_length=1)
    status: CaptureStatus = CaptureStatus.COMPLETE
    title: str | None = None
    collections: tuple[CollectionMembership, ...] = ()
    limitations: tuple[str, ...] = ()
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


DEFAULT_LLM_BASE_URL = "https://api.reformboss.com/v1"
DEFAULT_LLM_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash"
DEFAULT_LLM_CONFIG_PATH = Path("data/llm.json")


@dataclass(frozen=True)
class LlmConfig:
    base_url: str
    api_key: str = field(repr=False)
    model: str


def _read_llm_config_file(path: Path) -> Mapping[str, str]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read LLM config file: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError("LLM config file must contain a JSON object")
    return {key: value for key, value in data.items() if isinstance(value, str)}


def resolve_llm_config(
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> LlmConfig:
    environment = os.environ if environ is None else environ
    path = DEFAULT_LLM_CONFIG_PATH if config_path is None else config_path
    file_config = _read_llm_config_file(path)
    resolved_base_url = (
        base_url
        or environment.get("EV_LLM_BASE_URL")
        or file_config.get("base_url")
        or DEFAULT_LLM_BASE_URL
    )
    resolved_api_key = api_key or environment.get("EV_LLM_API_KEY") or file_config.get("api_key")
    resolved_model = (
        model or environment.get("EV_LLM_MODEL") or file_config.get("model") or DEFAULT_LLM_MODEL
    )
    if not resolved_api_key:
        raise ValueError(
            "LLM api_key is required: pass --api-key, set EV_LLM_API_KEY, or add data/llm.json"
        )
    return LlmConfig(base_url=resolved_base_url, api_key=resolved_api_key, model=resolved_model)


def _optional_chat_client(
    *,
    disabled: bool,
    base_url: str | None,
    api_key: str | None,
    model: str | None,
) -> tuple[ChatClient | None, str, str | None]:
    if disabled:
        return None, DEFAULT_LLM_MODEL, None
    try:
        config = resolve_llm_config(base_url=base_url, api_key=api_key, model=model)
    except ValueError as exc:
        return None, DEFAULT_LLM_MODEL, str(exc)
    return (
        OpenAIChatClient(
            OpenAIChatConfig(
                base_url=config.base_url,
                api_key=config.api_key,
                model=config.model,
            )
        ),
        config.model,
        None,
    )


def _load_projects(path: Path) -> tuple[Project, ...]:
    if not path.is_file():
        raise ValueError(f"projects file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read projects file: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError("projects file must contain a JSON object")
    return parse_projects(data)


def _build_classification_reader(
    *,
    projects_path: Path,
    derived_root: Path,
    packets_repository: FileSystemSourcePacketRepository,
) -> ClassificationReader:
    projects = _load_projects(projects_path) if projects_path.is_file() else ()
    entries = parse_index(FileSystemProjectFitIndex(derived_root).load())
    latest = latest_capture_per_source(packets_repository.iter_packets())
    source_collections = {
        source_id: tuple(membership.name for membership in packet.collections)
        for source_id, packet in latest.items()
    }
    return ClassificationReader(
        entries,
        projects,
        source_collections=source_collections,
    )


def _build_aspect_reader(derived_root: Path) -> AspectReader:
    return AspectReader(parse_aspect_index(FileSystemAspectFitIndex(derived_root).load()))


def _build_resource_reader(derived_root: Path) -> ResourceReader:
    snapshot = FileSystemRegistrySnapshotStore(derived_root).load_latest()
    return ResourceReader(
        parse_resource_index(FileSystemResourceEnrichmentIndex(derived_root).load()),
        snapshot.candidates if snapshot is not None else (),
    )


def _with_profiles(projects: tuple[Project, ...], profiles_root: Path) -> tuple[Project, ...]:
    notes = FileSystemHumanNoteStore(profiles_root)
    result: list[Project] = []
    for project in projects:
        content = notes.read(f"{project.id}.md")
        profile = note_body(content) if content is not None else project.profile
        result.append(replace(project, profile=profile))
    return tuple(result)


def _project_names(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    return {project.id: project.name for project in _load_projects(path)}


def _registry_queue_builder(
    *,
    projects_path: Path,
    derived_root: Path,
    vault_root: Path,
    archive_root: Path | None = None,
) -> RegistryQueueBuilder:
    reader = CandidateDecisionReader(notes=FileSystemHumanNoteStore(vault_root / "candidates"))
    latest_captures_provider: Callable[[], Mapping[str, str]] | None = None
    if archive_root is not None:
        repository = FileSystemSourcePacketRepository(archive_root)

        def load_latest_captures() -> Mapping[str, str]:
            return {
                source_id: packet.capture_id
                for source_id, packet in latest_capture_per_source(
                    repository.iter_packets()
                ).items()
            }

        latest_captures_provider = load_latest_captures

    return RegistryQueueBuilder(
        routes=FileSystemRegistryRouteStore(derived_root),
        snapshots=FileSystemRegistrySnapshotStore(derived_root),
        decision_provider=reader.iter_decisions,
        latest_captures_provider=latest_captures_provider,
        projects=_project_names(projects_path),
    )


def _archive_capture(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest).resolve()
    manifest = CaptureManifest.model_validate_json(manifest_path.read_bytes())
    archive_root = Path(args.archive_dir).resolve()

    with ExitStack() as stack:
        payloads: list[ArtifactPayload] = []
        for artifact in manifest.artifacts:
            artifact_path = (manifest_path.parent / artifact.path).resolve()
            stream = stack.enter_context(artifact_path.open("rb"))
            payloads.append(
                ArtifactPayload(
                    role=artifact.role,
                    media_type=artifact.media_type,
                    stream=stream,
                    original_filename=artifact.original_filename or artifact_path.name,
                )
            )

        use_case = ArchiveCapture(
            artifacts=FileSystemArtifactStore(archive_root),
            packets=FileSystemSourcePacketRepository(archive_root),
        )
        result = use_case.handle(
            ArchiveCaptureCommand(
                source=manifest.source,
                captured_at=manifest.captured_at,
                collector=manifest.collector,
                artifacts=tuple(payloads),
                status=manifest.status,
                title=manifest.title,
                collections=manifest.collections,
                limitations=manifest.limitations,
                metadata=manifest.metadata,
            )
        )

    output = {
        "schema_version": result.packet.schema_version,
        "source_id": result.packet.source_id,
        "capture_id": result.packet.capture_id,
        "artifact_ids": [artifact.artifact_id for artifact in result.packet.artifacts],
        "created": result.created,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _archive_audit(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    artifacts = FileSystemArtifactStore(archive_root)
    report = ArchiveAudit(
        packets=FileSystemSourcePacketRepository(archive_root),
        artifacts=artifacts,
        inventory=artifacts,
        max_reported_issues=args.max_issues,
    ).run(verify_bytes=args.verify_bytes)
    output = {
        "ok": report.ok,
        "packets": report.packets,
        "artifact_references": report.artifact_references,
        "unique_artifacts": report.unique_artifacts,
        "valid_artifacts": report.valid_artifacts,
        "verify_bytes": report.verify_bytes,
        "issue_count": report.issue_count,
        "issues": [
            {
                "kind": issue.kind,
                "artifact_id": issue.artifact_id,
                "source_id": issue.source_id,
                "capture_id": issue.capture_id,
                "detail": issue.detail,
            }
            for issue in report.issues
        ],
        "issues_truncated": report.issues_truncated,
        "orphan_count": report.orphan_count,
        "orphan_artifacts": list(report.orphan_artifacts),
        "orphans_truncated": report.orphans_truncated,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if report.ok else 1


def _doctor(args: argparse.Namespace) -> int:
    report = Doctor(
        tools=SubprocessToolProbe(),
        environment=FileSystemEnvironmentProbe(),
        archive_dir=Path(args.archive_dir),
        derived_dir=Path(args.derived_dir),
        vault=Path(args.vault),
        projects=Path(args.projects),
        llm_config=Path(args.llm_config),
        languages=tuple(args.language.split("+")),
    ).build()
    if args.report_format == "markdown":
        print(render_doctor_markdown(report))
        return 0 if not report.blocking else 1
    print(json.dumps(doctor_to_dict(report), ensure_ascii=False, indent=2))
    return 0 if not report.blocking else 1


def _capture_report(args: argparse.Namespace) -> int:
    with SQLiteCaptureState(Path(args.control_db).resolve()) as state:
        report = CaptureReportBuilder(
            state=state,
            stale_after_seconds=args.stale_after_seconds,
            recent_errors_limit=args.recent_errors,
        ).build()
    if args.report_format == "markdown":
        print(render_capture_report_markdown(report))
        return 0
    duration = report.attempt_duration
    output = {
        "generated_at": report.generated_at.isoformat(),
        "total_jobs": report.total_jobs,
        "status_counts": report.status_counts,
        "kind_status_counts": report.kind_status_counts,
        "total_attempts": report.total_attempts,
        "attempt_status_counts": report.attempt_status_counts,
        "jobs_with_retries": report.jobs_with_retries,
        "retry_attempts": report.retry_attempts,
        "stale_running_candidates": report.stale_running_candidates,
        "attempt_duration_seconds": {
            "count": duration.count,
            "total": duration.total_seconds,
            "mean": duration.mean_seconds,
            "p50": duration.p50_seconds,
            "p95": duration.p95_seconds,
            "max": duration.max_seconds,
        },
        "recent_errors": [
            {
                "task_id": error.task_id,
                "capture_id": error.capture_id,
                "external_id": error.external_id,
                "canonical_url": error.canonical_url,
                "kind": error.kind.value,
                "status": error.status.value,
                "error": error.error,
                "updated_at": error.updated_at.isoformat(),
            }
            for error in report.recent_errors
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _parse_tiktok_export(args: argparse.Namespace) -> ExportParseResult:
    if args.limit is not None and args.limit < 1:
        raise ValueError("limit must be at least 1")
    parser = TikTokExportParser(naive_date_timezone=args.export_timezone)
    return parser.parse(
        Path(args.export).resolve(),
        file_format=args.file_format,
    )


def _task_summary(task: CaptureTask) -> dict[str, object]:
    return {
        "task_id": task.task_id,
        "source_id": task.source_id,
        "external_id": task.source.external_id,
        "kind": task.source.kind.value,
        "canonical_url": task.source.canonical_url,
        "saved_at": task.saved_at.isoformat() if task.saved_at else None,
        "collections": [collection.name for collection in task.collections],
        "raw_entry_count": len(task.raw_entries),
    }


def _issues_and_warnings(parsed: ExportParseResult) -> dict[str, object]:
    return {
        "issues": [
            {"entry_index": issue.entry_index, "reason": issue.reason} for issue in parsed.issues
        ],
        "warnings": list(parsed.warnings),
    }


def _tiktok_inspect(args: argparse.Namespace) -> int:
    parsed = _parse_tiktok_export(args)
    limit = args.limit if args.limit is not None else 20
    output = {
        "entries_read": parsed.entries_read,
        "unique_tasks": len(parsed.tasks),
        "returned_tasks": min(limit, len(parsed.tasks)),
        "items": [_task_summary(task) for task in parsed.tasks[:limit]],
        **_issues_and_warnings(parsed),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _run_tiktok_batch(
    args: argparse.Namespace,
    adapter: CaptureAdapter,
    *,
    partial_is_failure: bool,
    allowed_kinds: frozenset[SourceKind] | None = None,
) -> int:
    parsed = _parse_tiktok_export(args)
    matching_tasks = (
        parsed.tasks
        if allowed_kinds is None
        else [task for task in parsed.tasks if task.source.kind in allowed_kinds]
    )
    tasks = matching_tasks[: args.limit] if args.limit is not None else matching_tasks
    archive_root = Path(args.archive_dir).resolve()
    control_path = Path(args.control_db).resolve()
    archive = ArchiveCapture(
        artifacts=FileSystemArtifactStore(archive_root),
        packets=FileSystemSourcePacketRepository(archive_root),
    )
    with SQLiteCaptureState(control_path) as state:
        runner = CaptureBatchRunner(
            adapter=adapter,
            archive=archive,
            state=state,
            concurrency=args.concurrency,
            retry_policy=RetryPolicy(max_attempts=args.max_attempts),
        )
        results = asyncio.run(runner.run(tasks))

    counts = {status.value: 0 for status in BatchItemStatus}
    for result in results:
        counts[result.status.value] += 1
    output = {
        "operation": adapter.operation_key,
        "entries_read": parsed.entries_read,
        "unique_tasks": len(parsed.tasks),
        "matching_tasks": len(matching_tasks),
        "submitted_tasks": len(tasks),
        "results": counts,
        "archive_dir": str(archive_root),
        "control_db": str(control_path),
        **_issues_and_warnings(parsed),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    incomplete = counts[BatchItemStatus.FAILED.value]
    if partial_is_failure:
        incomplete += counts[BatchItemStatus.PARTIAL.value]
    return 1 if incomplete else 0


def _tiktok_import(args: argparse.Namespace) -> int:
    return _run_tiktok_batch(
        args,
        MetadataOnlyCaptureAdapter(),
        partial_is_failure=False,
    )


def _tiktok_download(args: argparse.Namespace) -> int:
    adapter = YtDlpTikTokAdapter(
        YtDlpConfig(
            executable=args.executable,
            temp_root=Path(args.temp_dir).resolve(),
            format_selector=args.format_selector,
            site_limit=args.site_limit,
            total_timeout_seconds=args.timeout,
            socket_timeout_seconds=args.socket_timeout,
            max_artifact_bytes=args.max_file_mb * 1024**2,
            min_free_bytes=args.min_free_mb * 1024**2,
            captions=not args.no_captions,
        )
    )
    return _run_tiktok_batch(args, adapter, partial_is_failure=True)


def _tiktok_slides(args: argparse.Namespace) -> int:
    adapter = GalleryDlTikTokSlidesAdapter(
        GalleryDlConfig(
            executable=args.executable,
            temp_root=Path(args.temp_dir).resolve(),
            site_limit=args.site_limit,
            total_timeout_seconds=args.timeout,
            socket_timeout_seconds=args.socket_timeout,
            max_slides=args.max_slides,
            max_slide_bytes=args.max_slide_mb * 1024**2,
            max_total_bytes=args.max_total_mb * 1024**2,
            min_free_bytes=args.min_free_mb * 1024**2,
        )
    )
    return _run_tiktok_batch(
        args,
        adapter,
        partial_is_failure=True,
        allowed_kinds=frozenset({SourceKind.SLIDESHOW}),
    )


def _import_collections(args: argparse.Namespace) -> int:
    if args.limit is not None and args.limit < 1:
        raise ValueError("limit must be at least 1")
    parsed = CollectionCaptureParser().parse(Path(args.file).resolve())
    tasks = parsed.tasks[: args.limit] if args.limit is not None else parsed.tasks
    archive_root = Path(args.archive_dir).resolve()
    control_path = Path(args.control_db).resolve()
    archive = ArchiveCapture(
        artifacts=FileSystemArtifactStore(archive_root),
        packets=FileSystemSourcePacketRepository(archive_root),
    )
    adapter = MetadataOnlyCaptureAdapter()
    with SQLiteCaptureState(control_path) as state:
        runner = CaptureBatchRunner(
            adapter=adapter,
            archive=archive,
            state=state,
            concurrency=args.concurrency,
        )
        results = asyncio.run(runner.run(tasks))

    counts = {status.value: 0 for status in BatchItemStatus}
    for result in results:
        counts[result.status.value] += 1
    output = {
        "operation": adapter.operation_key,
        "entries_read": parsed.entries_read,
        "unique_tasks": len(parsed.tasks),
        "submitted_tasks": len(tasks),
        "results": counts,
        "archive_dir": str(archive_root),
        "control_db": str(control_path),
        "issues": [
            {
                "collection_index": issue.collection_index,
                "item_index": issue.item_index,
                "reason": issue.reason,
            }
            for issue in parsed.issues
        ],
        "warnings": list(parsed.warnings),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if counts[BatchItemStatus.FAILED.value] else 0


def _fetch_slides(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    packets = FileSystemSourcePacketRepository(archive_root)
    report = FetchSlidesRunner(
        packets=packets,
        archive=ArchiveCapture(
            artifacts=FileSystemArtifactStore(archive_root),
            packets=packets,
        ),
        fetcher=SlidesImageFetcher(
            SlidesImageConfig(max_bytes=args.max_mb * 1024**2),
        ),
        resolver=GalleryDlImageResolver(
            GalleryDlImageResolverConfig(
                executable=args.executable,
                total_timeout_seconds=args.timeout,
            ),
        ),
    ).run(
        FetchSlidesQuery(
            collection=args.collection,
            limit=args.limit,
            max_slides=args.max_slides,
        )
    )
    output = {
        "collection": report.collection,
        "sources": report.sources,
        "images_downloaded": report.images_downloaded,
        "failed": report.failed,
        "created": report.created,
        "skipped": report.skipped,
        "results": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "status": item.status,
                "images_downloaded": item.images_downloaded,
                "failed_indexes": list(item.failed_indexes),
            }
            for item in report.results
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _fetch_covers(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    packets = FileSystemSourcePacketRepository(archive_root)
    artifacts = FileSystemArtifactStore(archive_root)
    full_media = bool(getattr(args, "full_media", False))
    videos = YtDlpTikTokAdapter(
        YtDlpConfig(
            executable=args.yt_dlp,
            temp_root=Path(args.temp_dir).resolve(),
            site_limit=args.site_limit,
            total_timeout_seconds=args.timeout,
            socket_timeout_seconds=args.socket_timeout,
            max_artifact_bytes=args.max_mb * 1024**2,
            min_free_bytes=args.min_free_mb * 1024**2,
            covers_only=not full_media,
            impersonate=args.impersonate,
            format_selector=str(getattr(args, "video_format", "best") or "best"),
        )
    )
    slideshows = GalleryDlTikTokSlidesAdapter(
        GalleryDlConfig(
            executable=args.gallery_dl,
            temp_root=Path(args.temp_dir).resolve(),
            site_limit=args.site_limit,
            total_timeout_seconds=args.timeout,
            socket_timeout_seconds=args.socket_timeout,
            max_slides=50 if full_media else 1,
            max_slide_bytes=args.max_mb * 1024**2,
            max_total_bytes=args.max_mb * 1024**2,
            min_free_bytes=args.min_free_mb * 1024**2,
        )
    )
    kinds = (
        frozenset(SourceKind(item) for item in args.kind)
        if args.kind
        else frozenset({SourceKind.VIDEO, SourceKind.SLIDESHOW})
    )
    report = asyncio.run(
        CoverBackfillRunner(
            packets=packets,
            artifacts=artifacts,
            archive=ArchiveCapture(
                artifacts=artifacts,
                packets=packets,
            ),
            videos=videos,
            slideshows=slideshows,
            concurrency=args.concurrency,
        ).run(
            CoverBackfillQuery(
                collections=tuple(args.collection),
                kinds=kinds,
                limit=args.limit,
                skip_existing=not args.include_existing,
                full_media=full_media,
                source_ids=tuple(args.source_id or ()),
            )
        )
    )
    output = {
        "operations": {
            "video": videos.operation_key,
            "slideshow": slideshows.operation_key,
        },
        "selected": report.selected,
        "created": report.created,
        "skipped": report.skipped,
        "failed": report.failed,
        "results": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "status": item.status,
                "reason": item.reason,
            }
            for item in report.results
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _ocr_adapter(args: argparse.Namespace) -> TesseractOcrAdapter:
    return TesseractOcrAdapter(
        TesseractConfig(
            executable=args.executable,
            temp_root=Path(args.temp_dir).resolve(),
            tessdata_dir=Path(args.tessdata_dir).resolve() if args.tessdata_dir else None,
            language=args.language,
            page_segmentation_mode=args.psm,
            timeout_seconds=args.timeout,
            max_input_bytes=args.max_input_mb * 1024**2,
            max_output_bytes=args.max_output_kb * 1024,
            min_free_bytes=args.min_free_mb * 1024**2,
        )
    )


def _run_ocr(args: argparse.Namespace, query: OcrBacklogQuery) -> int:
    archive_root = Path(args.archive_dir).resolve()
    adapter = _ocr_adapter(args)
    report = OcrBacklogRunner(
        packets=FileSystemSourcePacketRepository(archive_root),
        artifacts=FileSystemArtifactStore(archive_root),
        extractions=FileSystemExtractionRepository(Path(args.derived_dir).resolve()),
        adapter=adapter,
        concurrency=args.concurrency,
    ).run(query)
    duration = report.item_duration
    output = {
        "capture_id": query.capture_id,
        "matched_captures": report.matched_captures,
        "selected_captures": report.selected_captures,
        "total_images": report.total_images,
        "selected_images": report.selected_images,
        "results": {
            "created": report.created,
            "skipped": report.skipped,
            "failed": report.failed,
        },
        "wall_seconds": report.wall_seconds,
        "item_duration_seconds": {
            "count": duration.count,
            "total": duration.total_seconds,
            "mean": duration.mean_seconds,
            "p50": duration.p50_seconds,
            "p95": duration.p95_seconds,
            "max": duration.max_seconds,
        },
        "records": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "artifact_id": item.artifact_id,
                "slide": item.slide,
                "created": item.status == "created",
                "extraction_id": item.record.extraction_id,
                "request_id": item.record.request_id,
                "excerpt": item.record.excerpt,
                "limitations": list(item.record.limitations),
            }
            for item in report.results
            if item.record is not None
        ],
        "issues": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "slide": item.slide,
                "error": item.error,
            }
            for item in report.results
            if item.status == "failed"
        ],
    }
    if args.report:
        document = build_ocr_backlog_report(
            operation=args.command,
            query=query,
            report=report,
            adapter=adapter,
            runtime={
                "timeout_seconds": args.timeout,
                "max_input_bytes": args.max_input_mb * 1024**2,
                "max_output_bytes": args.max_output_kb * 1024,
                "min_free_bytes": args.min_free_mb * 1024**2,
            },
        )
        report_path = Path(args.report).resolve()
        data = (
            json.dumps(
                document.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        write_immutable_bytes(report_path, data)
        output["report_path"] = str(report_path)
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _transcribe(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    report = TranscribeRunner(
        packets=FileSystemSourcePacketRepository(archive_root),
        artifacts=FileSystemArtifactStore(archive_root),
        transcriber=FasterWhisperTranscriber(
            FasterWhisperConfig(
                model_size=args.model,
                device=args.device,
                compute_type=args.compute_type,
                language=args.language,
                cpu_threads=args.cpu_threads,
                num_workers=args.num_workers,
                batch_size=int(getattr(args, "batch_size", 1) or 1),
                temp_root=Path(args.temp_dir).resolve(),
                max_media_bytes=args.max_mb * 1024**2,
            )
        ),
        extractions=FileSystemExtractionRepository(derived_root),
    ).run(
        TranscribeQuery(
            collections=tuple(args.collection or ()),
            source_ids=tuple(args.source_id or ()),
            limit=args.limit,
            refresh=args.refresh,
        )
    )
    output = {
        "selected": report.selected,
        "created": report.created,
        "skipped": report.skipped,
        "failed": report.failed,
        "segments": report.segments,
        "records": report.records,
        "results": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "status": item.status,
                "segments": item.segments,
                "records": item.records,
                "error": item.error,
            }
            for item in report.results
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _frames_ocr(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    report = FramesOcrRunner(
        packets=FileSystemSourcePacketRepository(archive_root),
        artifacts=FileSystemArtifactStore(archive_root),
        frames=FfmpegFrameExtractor(
            FfmpegFrameConfig(
                executable=args.ffmpeg,
                temp_root=Path(args.frames_temp_dir).resolve(),
                timeout_seconds=args.ffmpeg_timeout,
                max_frame_bytes=args.frame_max_mb * 1024**2,
                max_video_bytes=args.video_max_mb * 1024**2,
            )
        ),
        ocr=TesseractOcrAdapter(
            TesseractConfig(
                executable=args.executable,
                temp_root=Path(args.temp_dir).resolve(),
                tessdata_dir=Path(args.tessdata_dir).resolve() if args.tessdata_dir else None,
                language=args.language,
                page_segmentation_mode=args.psm,
                timeout_seconds=args.timeout,
                max_input_bytes=args.max_input_mb * 1024**2,
                max_output_bytes=args.max_output_kb * 1024,
                min_free_bytes=args.min_free_mb * 1024**2,
            )
        ),
        extractions=FileSystemExtractionRepository(derived_root),
    ).run(
        FramesOcrQuery(
            collections=tuple(args.collection or ()),
            source_ids=tuple(args.source_id or ()),
            limit=args.limit,
            interval_seconds=args.interval,
            max_frames=args.max_frames,
            concurrency=args.concurrency,
        )
    )
    output = {
        "selected": report.selected,
        "created": report.created,
        "skipped": report.skipped,
        "failed": report.failed,
        "frames": report.frames,
        "records": report.records,
        "results": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "status": item.status,
                "frames": item.frames,
                "records": item.records,
                "error": item.error,
            }
            for item in report.results
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _ocr_capture(args: argparse.Namespace) -> int:
    packets = FileSystemSourcePacketRepository(Path(args.archive_dir).resolve())
    packet = next(
        (item for item in packets.iter_packets() if item.capture_id == args.capture_id),
        None,
    )
    if packet is None:
        raise ValueError("capture not found")
    if not any(artifact.role == ArtifactRole.ORIGINAL_IMAGE for artifact in packet.artifacts):
        raise ValueError("capture has no original images")
    return _run_ocr(
        args,
        OcrBacklogQuery(
            capture_limit=1,
            slide_limit=args.limit,
            capture_id=packet.capture_id,
            latest_only=False,
        ),
    )


def _ocr_backlog(args: argparse.Namespace) -> int:
    return _run_ocr(
        args,
        OcrBacklogQuery(
            capture_limit=args.capture_limit,
            slide_limit=args.slide_limit,
            collection=args.collection,
            kind=SourceKind(args.kind) if args.kind else None,
            status=CaptureStatus(args.status) if args.status else None,
            latest_only=not args.all_captures,
        ),
    )


def _ocr_evaluate(args: argparse.Namespace) -> int:
    evaluation_set = OcrEvaluationSet.model_validate_json(Path(args.samples).read_bytes())
    batch_reports = tuple(
        OcrBacklogReportDocument.model_validate_json(Path(path).read_bytes())
        for path in args.batch_report
    )
    report = OcrEvaluator(
        extractions=FileSystemExtractionRepository(Path(args.derived_dir).resolve()),
        max_text_chars=args.max_text_chars,
    ).evaluate(evaluation_set, batch_reports=batch_reports)
    if args.output:
        output_path = Path(args.output).resolve()
        data = (
            json.dumps(
                report.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        write_immutable_bytes(output_path, data)
    print(json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2))
    unresolved = report.summary.failed + report.summary.missing + report.summary.oversized
    return 1 if unresolved else 0


def _project_obsidian(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    vault_root = Path(args.vault).resolve()
    generated_root = vault_root / "_generated" / "sourcefolio"
    packets = FileSystemSourcePacketRepository(archive_root)
    store = FileSystemProjectionStore(generated_root)
    extractions = FileSystemExtractionRepository(derived_root)
    notes = FileSystemItemNoteStore(derived_root)
    projection = SourceCardProjection(
        packets=packets,
        artifacts=FileSystemArtifactStore(archive_root),
        store=store,
        extractions=extractions,
        notes=notes,
        visual_notes=FileSystemVisualNoteStore(derived_root),
    )
    documents = projection.rebuild()
    overview_documents = ObsidianOverviewProjection(
        packets=packets,
        store=store,
        extractions=extractions,
    ).rebuild()
    generated_prefix = generated_root.relative_to(vault_root).as_posix()
    collection_documents = CollectionIndexProjection(
        packets=packets,
        store=store,
        generated_prefix=generated_prefix,
    ).rebuild()
    dashboard_documents = TriageDashboardProjection(store=store).rebuild()
    project_fit_index = FileSystemProjectFitIndex(derived_root)
    projects_path = Path(args.projects)
    projects = _load_projects(projects_path) if projects_path.is_file() else ()
    repo_node_documents = RepoNodeProjection(
        packets=packets,
        store=store,
        repo_cache=FileSystemLlmCache(derived_root, namespace=RepoCatalogRunner.NAMESPACE),
        project_fit_index=project_fit_index,
        generated_prefix=generated_prefix,
        projects=projects,
    ).rebuild()
    graph_documents = KnowledgeGraphProjection(
        packets=packets,
        store=store,
        project_fit_index=project_fit_index,
        registry=_registry_queue_builder(
            projects_path=projects_path,
            derived_root=derived_root,
            vault_root=vault_root,
            archive_root=archive_root,
        ),
        generated_prefix=generated_prefix,
    ).rebuild()
    decision_documents = DecisionIndexProjection(
        notes=FileSystemHumanNoteStore(vault_root / "decisions"),
        store=store,
        note_prefix="",
    ).rebuild()
    tag_documents = TagIndexProjection(
        store=store,
        notes=notes,
        generated_prefix=generated_prefix,
    ).rebuild()
    ideas_created = 0
    ideas_skipped = 0
    if args.scaffold_ideas:
        scaffold = IdeaScaffolder(
            packets=packets,
            notes=FileSystemHumanNoteStore(vault_root / "ideas"),
        ).scaffold()
        ideas_created = scaffold.created
        ideas_skipped = scaffold.skipped
    output = {
        "documents": documents,
        "overview_documents": overview_documents,
        "collection_documents": collection_documents,
        "dashboard_documents": dashboard_documents,
        "repo_node_documents": repo_node_documents,
        "graph_documents": graph_documents,
        "decision_documents": decision_documents,
        "tag_documents": tag_documents,
        "ideas_created": ideas_created,
        "ideas_skipped": ideas_skipped,
        "generated_root": str(generated_root / SourceCardProjection.NAMESPACE),
        "overview_root": str(generated_root / ObsidianOverviewProjection.NAMESPACE),
        "collections_root": str(generated_root / CollectionIndexProjection.NAMESPACE),
        "dashboards_root": str(generated_root / TriageDashboardProjection.NAMESPACE),
        "entities_root": str(generated_root / RepoNodeProjection.NAMESPACE),
        "graph_root": str(generated_root / KnowledgeGraphProjection.NAMESPACE),
        "decisions_root": str(generated_root / DecisionIndexProjection.NAMESPACE),
        "tags_root": str(generated_root / TagIndexProjection.NAMESPACE),
        "ideas_root": str(vault_root / "ideas"),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _render_ui(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    vault_root = Path(args.vault).resolve()
    generated_root = vault_root / "_generated" / "sourcefolio"
    store = FileSystemProjectionStore(generated_root)
    builder = _registry_queue_builder(
        projects_path=Path(getattr(args, "projects", "data/projects.json")),
        derived_root=derived_root,
        vault_root=vault_root,
        archive_root=archive_root,
    )
    projection = UiViewProjection(
        packets=FileSystemSourcePacketRepository(archive_root),
        artifacts=FileSystemArtifactStore(archive_root),
        store=store,
        extractions=FileSystemExtractionRepository(derived_root),
        notes=FileSystemHumanNoteStore(vault_root / "ideas"),
        item_notes=FileSystemItemNoteStore(derived_root),
        visual_notes=FileSystemVisualNoteStore(derived_root),
        limit=args.limit,
        registry=builder,
    )
    items = projection.rebuild()
    store.replace_namespace(
        RegistryViewProjection.NAMESPACE,
        RegistryViewProjection(
            generated_prefix=generated_root.relative_to(vault_root).as_posix()
        ).render(builder.build()),
    )
    output_path = generated_root / UiViewProjection.NAMESPACE / "index.html"
    if args.open:
        webbrowser.open(output_path.as_uri())
    output = {
        "output": str(output_path),
        "items": items,
        "namespace": UiViewProjection.NAMESPACE,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _newest_mtime(root: Path, pattern: str) -> float:
    newest = 0.0
    try:
        for path in root.glob(pattern):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
    except OSError:
        return newest
    return newest


def _ui_data_stamp(vault_root: Path, derived_root: Path) -> Callable[[], object]:
    def stamp() -> object:
        return (
            _newest_mtime(vault_root / "ideas", "*.md"),
            _newest_mtime(vault_root / "candidates", "*.md"),
            _newest_mtime(vault_root / "outcomes", "*.md"),
            _newest_mtime(derived_root / "item-notes", "*/*.json"),
            _newest_mtime(derived_root / "registry", "latest.json"),
            _newest_mtime(derived_root / "project-fit", "index.json"),
            _newest_mtime(derived_root / "aspect-fit", "index.json"),
            _newest_mtime(derived_root / "resource-enrichment", "index.json"),
        )

    return stamp


def _build_serve_server(args: argparse.Namespace) -> UiHttpServer:
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    vault_root = Path(args.vault).resolve()
    packets_repository = FileSystemSourcePacketRepository(archive_root)
    builder = _registry_queue_builder(
        projects_path=Path(getattr(args, "projects", "data/projects.json")),
        derived_root=derived_root,
        vault_root=vault_root,
        archive_root=archive_root,
    )
    artifacts = FileSystemArtifactStore(archive_root)
    extractions = FileSystemExtractionRepository(derived_root)
    serve_projects_path = Path(getattr(args, "projects", "data/projects.json"))
    serve_projects = _load_projects(serve_projects_path) if serve_projects_path.is_file() else ()
    classification = ClassificationReader(
        parse_index(FileSystemProjectFitIndex(derived_root).load()),
        serve_projects,
        source_collections={
            source_id: tuple(membership.name for membership in packet.collections)
            for source_id, packet in latest_capture_per_source(
                packets_repository.iter_packets()
            ).items()
        },
    )
    project_names = {project.id: project.name for project in serve_projects}
    aspect_reader = _build_aspect_reader(derived_root)
    resource_reader = _build_resource_reader(derived_root)
    projection = UiViewProjection(
        packets=packets_repository,
        artifacts=artifacts,
        store=FileSystemProjectionStore(vault_root / "_generated" / "sourcefolio"),
        extractions=extractions,
        notes=FileSystemHumanNoteStore(vault_root / "ideas"),
        item_notes=FileSystemItemNoteStore(derived_root),
        visual_notes=FileSystemVisualNoteStore(derived_root),
        uri_prefix="/artifacts/",
        registry=builder,
        classification=classification,
        projects=project_names,
        aspect_reader=aspect_reader,
        aspect_tags=ASPECT_TAGS,
        resource_reader=resource_reader,
    )
    max_text_bytes = int(getattr(args, "max_text_kb", 1024)) * 1024
    search_builder = SearchIndexBuilder(
        packets=packets_repository,
        artifacts=artifacts,
        extractions=extractions,
        max_text_artifact_bytes=max_text_bytes,
    )
    client, model, _llm_error = _optional_chat_client(
        disabled=bool(getattr(args, "no_llm", False)),
        base_url=getattr(args, "base_url", None),
        api_key=getattr(args, "api_key", None),
        model=getattr(args, "model", None),
    )
    ask_runner = AskRunner(
        pack_builder=EvidencePackBuilder(
            packets=packets_repository,
            artifacts=artifacts,
            artifact_locator=artifacts,
            extractions=extractions,
            max_text_artifact_bytes=max_text_bytes,
        ),
        client=client,
        cache=FileSystemLlmCache(derived_root, namespace=AskRunner.CACHE_NAMESPACE),
        model=model,
    )
    return UiHttpServer(
        projection=projection,
        artifacts=artifacts,
        notes=NoteWriter(notes=FileSystemHumanNoteStore(vault_root / "ideas")),
        packets=latest_capture_per_source(packets_repository.iter_packets()),
        packets_repository=packets_repository,
        search_builder=search_builder,
        ask_runner=ask_runner,
        query_log=QueryLog(
            Path(getattr(args, "query_log", "data/control/query-log.jsonl")).resolve()
        ),
        registry=builder,
        decision_writer=CandidateDecisionWriter(
            notes=FileSystemHumanNoteStore(vault_root / "candidates"),
            clock=lambda: datetime.now(UTC),
        ),
        classification=classification,
        projects=project_names,
        aspect_reader=aspect_reader,
        aspect_tags=ASPECT_TAGS,
        outcome_store=FileSystemHumanNoteStore(vault_root / "outcomes"),
        host=args.host,
        port=args.port,
        stamp=_ui_data_stamp(vault_root, derived_root),
    )


def _serve(args: argparse.Namespace) -> int:
    vault_root = Path(args.vault).resolve()
    server = _build_serve_server(args)
    output = {
        "url": server.url,
        "sources": server.sources,
        "vault": str(vault_root / "ideas"),
    }
    print(json.dumps(output, ensure_ascii=False), flush=True)
    if args.open:
        webbrowser.open(server.url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


def _set_note(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    vault_root = Path(args.vault).resolve()
    clear_fields = {"my-title": "my_title", "why": "why_saved"}
    result = NoteSetter(
        packets=FileSystemSourcePacketRepository(archive_root),
        notes=FileSystemHumanNoteStore(vault_root / "ideas"),
    ).set(
        args.source_id,
        my_title=args.my_title,
        why_saved=args.why,
        status=args.status,
        clear=tuple(clear_fields[choice] for choice in args.clear),
    )
    if result is None:
        print(
            json.dumps({"error": f"unknown source_id: {args.source_id}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    output = {
        "note": str(vault_root / "ideas" / result.note),
        "created": result.created,
        "applied": result.applied,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _scaffold_projects(args: argparse.Namespace) -> int:
    projects = _load_projects(Path(args.projects))
    vault_root = Path(args.vault).resolve()
    result = ProjectProfileScaffolder(
        FileSystemHumanNoteStore(vault_root / "projects"),
    ).scaffold(projects)
    output = {
        "created": result.created,
        "skipped": result.skipped,
        "created_paths": list(result.created_paths),
        "projects_root": str(vault_root / "projects"),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _profile_draft(args: argparse.Namespace) -> int:
    vault_root = Path(args.vault).resolve()
    drafter = ProfileDrafter(
        reader=FileSystemRepoReader(),
        notes=FileSystemHumanNoteStore(vault_root / "projects"),
    )
    selected: tuple[Project, ...]
    if args.repo:
        if not args.id:
            raise ValueError("--id is required when --repo is given")
        selected = (Project(id=args.id, name=args.id, description="", repo_path=args.repo),)
    else:
        projects = _load_projects(Path(args.projects))
        selected = tuple(project for project in projects if project.repo_path.strip())
        if args.limit is not None:
            selected = selected[: args.limit]
    result = ProfileDraftResult(outcomes=tuple(drafter.draft(project) for project in selected))
    output = {
        "created": result.created,
        "skipped": result.skipped,
        "created_paths": list(result.created_paths),
        "projects_root": str(vault_root / "projects"),
        "errors": list(result.errors),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if result.errors else 0


def _decision_new(args: argparse.Namespace) -> int:
    vault_root = Path(args.vault).resolve()
    draft = DecisionDraft(
        title=args.title,
        problem=args.problem,
        options=tuple(args.option or ()),
        chosen=args.chosen,
        rationale=args.rationale,
        follow_ups=tuple(args.follow_up or ()),
        projects=tuple(args.project or ()),
        tags=tuple(args.tag or ()),
        date=args.date or datetime.now(UTC).date().isoformat(),
    )
    created = DecisionScaffolder(
        FileSystemHumanNoteStore(vault_root / "decisions"),
    ).scaffold(draft)
    output = {
        "created": created,
        "path": DecisionScaffolder.path_for(draft),
        "decisions_root": str(vault_root / "decisions"),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _decision_search(args: argparse.Namespace) -> int:
    vault_root = Path(args.vault).resolve()
    hits = DecisionSearch(
        FileSystemHumanNoteStore(vault_root / "decisions"),
        note_prefix="",
    ).search(args.query, args.limit)
    output = {
        "count": len(hits),
        "hits": [asdict(hit) for hit in hits],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _outcome_new(args: argparse.Namespace) -> int:
    vault_root = Path(args.vault).resolve()
    try:
        draft = OutcomeDraft(
            title=args.title,
            kind=OutcomeKind(args.kind),
            date=args.date or datetime.now(UTC).date().isoformat(),
            source_id=args.source_id,
            decision=args.decision,
            rating=args.rating,
            text=args.text or "",
            tags=tuple(args.tag or ()),
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    created = OutcomeScaffolder(
        FileSystemHumanNoteStore(vault_root / "outcomes"),
    ).scaffold(draft)
    output = {
        "created": created,
        "path": OutcomeScaffolder.path_for(draft),
        "outcomes_root": str(vault_root / "outcomes"),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _outcome_list(args: argparse.Namespace) -> int:
    vault_root = Path(args.vault).resolve()
    log = OutcomeLog(
        FileSystemHumanNoteStore(vault_root / "outcomes"),
        note_prefix="",
    )
    if args.source_id:
        records = log.for_source(args.source_id)
    elif args.decision:
        records = log.for_decision(args.decision)
    else:
        records = log.records()
    limited = records[: args.limit]
    output = {
        "count": len(limited),
        "outcomes": [asdict(record) for record in limited],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _dedup_candidates(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    report = DedupDetector(
        FileSystemSourcePacketRepository(archive_root),
        similarity_threshold=args.threshold,
    ).detect()
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    return 0


def _merge_record(args: argparse.Namespace) -> int:
    vault_root = Path(args.vault).resolve()
    try:
        draft = MergeDraft(
            canonical=args.canonical,
            merged=tuple(args.merged),
            reason=args.reason,
            date=args.date or datetime.now(UTC).date().isoformat(),
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    created = MergeRecorder(
        FileSystemHumanNoteStore(vault_root / "merges"),
    ).record(draft)
    output = {
        "created": created,
        "path": MergeRecorder.path_for(draft),
        "merges_root": str(vault_root / "merges"),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _merge_list(args: argparse.Namespace) -> int:
    vault_root = Path(args.vault).resolve()
    log = MergeLog(
        FileSystemHumanNoteStore(vault_root / "merges"),
        note_prefix="",
    )
    records = log.records()[: args.limit]
    output = {
        "count": len(records),
        "merges": [asdict(record) for record in records],
        "canonical_map": log.canonical_map(),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _quickstart(args: argparse.Namespace) -> int:
    demo_dir = Path(args.demo_dir).resolve()
    archive_dir = demo_dir / "archive"
    artifacts = FileSystemArtifactStore(archive_dir)
    result = run_quickstart(
        demo_dir=demo_dir,
        artifacts=artifacts,
        artifacts_locator=artifacts,
        packets=FileSystemSourcePacketRepository(archive_dir),
        store=FileSystemProjectionStore(demo_dir / "vault" / "_generated" / "sourcefolio"),
        manifest_path=Path(args.manifest).resolve() if args.manifest else None,
    )
    print(result.model_dump_json(indent=2))
    return 0


def _install_schedule(args: argparse.Namespace) -> int:
    result = install_schedule(
        interval_minutes=args.interval,
        task_name=args.task_name,
        dry_run=args.dry_run,
        extra_args=tuple(args.refresh_arg or ()),
    )
    print(result.model_dump_json(indent=2))
    if result.ok:
        return 0
    return 1


def _uninstall_schedule(args: argparse.Namespace) -> int:
    result = uninstall_schedule(
        task_name=args.task_name,
        dry_run=args.dry_run,
    )
    print(result.model_dump_json(indent=2))
    if result.ok:
        return 0
    return 1


def _context(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    vault_root = Path(args.vault).resolve()
    generated_root = vault_root / "_generated" / "sourcefolio"
    projects_path = Path(args.projects)
    projects = _load_projects(projects_path) if projects_path.is_file() else ()
    generated_prefix = generated_root.relative_to(vault_root).as_posix()
    builder = ContextBriefBuilder(
        packets=FileSystemSourcePacketRepository(archive_root),
        project_fit_index=FileSystemProjectFitIndex(derived_root),
        projects=projects,
        profiles=FileSystemHumanNoteStore(vault_root / "projects"),
        decisions=FileSystemHumanNoteStore(vault_root / "decisions"),
        ideas=FileSystemHumanNoteStore(vault_root / "ideas"),
        registry=_registry_queue_builder(
            projects_path=projects_path,
            derived_root=derived_root,
            vault_root=vault_root,
        ),
        generated_prefix=generated_prefix,
    )
    brief = builder.build()
    store = FileSystemProjectionStore(generated_root)
    store.replace_namespace(
        ContextBriefProjection.NAMESPACE,
        ContextBriefProjection(store=store).render(brief),
    )
    if args.context_format == "markdown":
        print(render_markdown(brief, generated_prefix=generated_prefix))
    else:
        print(render_json(brief))
    return 0


def _scaffold_ideas(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    vault_root = Path(args.vault).resolve()
    result = IdeaScaffolder(
        packets=FileSystemSourcePacketRepository(archive_root),
        notes=FileSystemHumanNoteStore(vault_root / "ideas"),
    ).scaffold()
    output = {
        "created": result.created,
        "skipped": result.skipped,
        "created_paths": list(result.created_paths),
        "ideas_root": str(vault_root / "ideas"),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _item_note_progress(position: int, total: int, status: str) -> None:
    print(f"[{position}/{total}] {status}", file=sys.stderr)


def _item_note(args: argparse.Namespace) -> int:
    config = resolve_llm_config(
        base_url=args.base_url,
        api_key=args.api_key,
        model=args.model,
    )
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    collections = tuple(args.collection or ())
    if not collections:
        print(
            "no --collection given: describing the latest capture of every source; "
            "this can be large",
            file=sys.stderr,
        )
    report = ItemNoteRunner(
        packets=FileSystemSourcePacketRepository(archive_root),
        client=OpenAIChatClient(
            OpenAIChatConfig(
                base_url=config.base_url,
                api_key=config.api_key,
                model=config.model,
                max_tokens=getattr(args, "max_tokens", None),
            )
        ),
        cache=FileSystemLlmCache(derived_root, namespace=ItemNoteRunner.CACHE_NAMESPACE),
        notes=FileSystemItemNoteStore(derived_root),
        model=config.model,
        extractions=FileSystemExtractionRepository(derived_root),
        visual_notes=FileSystemVisualNoteStore(derived_root),
        progress=_item_note_progress,
    ).run(
        ItemNoteQuery(
            collections=collections,
            source_ids=tuple(args.source_id or ()),
            limit=args.limit,
            refresh=args.refresh,
            dry_run=args.dry_run,
            max_ocr_kb=args.max_ocr_kb,
            concurrency=args.concurrency,
            batch_size=int(getattr(args, "batch_size", 1) or 1),
        )
    )
    output: dict[str, object] = {
        "collections": list(report.collections),
        "all_collections": not report.collections,
        "model": report.model,
        "items_scanned": report.items_scanned,
        "processed": report.processed,
        "skipped_cached": report.skipped_cached,
        "failed": report.failed,
        "low_confidence": report.low_confidence,
        "concurrency": args.concurrency,
        "dry_run": report.dry_run,
        "notes_root": str(derived_root / FileSystemItemNoteStore.NAMESPACE),
        "results": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "status": item.status,
                "error": item.error,
            }
            for item in report.results
        ],
    }
    if report.dry_run:
        print(f"dry-run: {report.items_scanned} item(s) planned", file=sys.stderr)
        for position, (system_prompt, user_prompt) in enumerate(report.previews, start=1):
            print(f"--- preview {position} system ---", file=sys.stderr)
            print(system_prompt, file=sys.stderr)
            print(f"--- preview {position} user ---", file=sys.stderr)
            print(user_prompt, file=sys.stderr)
    if args.report:
        report_path = Path(args.report).resolve()
        data = (json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        write_immutable_bytes(report_path, data)
        output["report_path"] = str(report_path)
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _llm_catalog(args: argparse.Namespace) -> int:
    config = resolve_llm_config(
        base_url=args.base_url,
        api_key=args.api_key,
        model=args.model,
    )
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    vault_root = Path(args.vault).resolve()
    generated_root = vault_root / "_generated" / "sourcefolio"
    report = LlmCatalogRunner(
        packets=FileSystemSourcePacketRepository(archive_root),
        client=OpenAIChatClient(
            OpenAIChatConfig(
                base_url=config.base_url,
                api_key=config.api_key,
                model=config.model,
            )
        ),
        cache=FileSystemLlmCache(derived_root, namespace=LlmCatalogRunner.NAMESPACE),
        model=config.model,
        generated_prefix=generated_root.relative_to(vault_root).as_posix(),
    ).run(
        LlmCatalogQuery(
            collection=args.collection,
            limit=args.limit,
            refresh=args.refresh,
            dry_run=args.dry_run,
        )
    )
    note_path: str | None = None
    if report.note is not None:
        FileSystemProjectionStore(generated_root).merge_namespace(
            LlmCatalogRunner.NAMESPACE,
            [report.note],
        )
        note_path = str(generated_root / LlmCatalogRunner.NAMESPACE / report.note.path)
    output = {
        "collection": report.collection,
        "model": report.model,
        "processed": report.processed,
        "skipped_cached": report.skipped_cached,
        "unresolved": report.unresolved,
        "failed": report.failed,
        "catalog_size": report.catalog_size,
        "dry_run": report.dry_run,
        "note_path": note_path,
        "results": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "status": item.status,
                "error": item.error,
            }
            for item in report.results
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _repo_catalog(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    vault_root = Path(args.vault).resolve()
    generated_root = vault_root / "_generated" / "sourcefolio"
    token = args.token or os.environ.get("GITHUB_TOKEN")
    report = RepoCatalogRunner(
        packets=FileSystemSourcePacketRepository(archive_root),
        fetcher=GitHubRepoClient(GitHubRepoConfig(token=token)),
        cache=FileSystemLlmCache(derived_root, namespace=RepoCatalogRunner.NAMESPACE),
        generated_prefix=generated_root.relative_to(vault_root).as_posix(),
    ).run(
        RepoCatalogQuery(
            collection=args.collection,
            limit=args.limit,
            refresh=args.refresh,
            dry_run=args.dry_run,
        )
    )
    note_path: str | None = None
    if report.note is not None:
        FileSystemProjectionStore(generated_root).merge_namespace(
            RepoCatalogRunner.NAMESPACE,
            [report.note],
        )
        note_path = str(generated_root / RepoCatalogRunner.NAMESPACE / report.note.path)
    output = {
        "collection": report.collection,
        "repos_found": report.repos_found,
        "fetched": report.fetched,
        "skipped_cached": report.skipped_cached,
        "failed": report.failed,
        "skipped_non_github": report.skipped_non_github,
        "dry_run": report.dry_run,
        "note_path": note_path,
        "results": [
            {
                "repository": item.repository,
                "url": item.url,
                "status": item.status,
                "error": item.error,
            }
            for item in report.results
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _project_fit_progress(position: int, total: int, status: str) -> None:
    print(f"[{position}/{total}] {status}", file=sys.stderr)


def _project_fit(args: argparse.Namespace) -> int:
    projects = _load_projects(Path(args.projects))
    if args.profiles:
        projects = _with_profiles(projects, Path(args.profiles).resolve())
    config = resolve_llm_config(
        base_url=args.base_url,
        api_key=args.api_key,
        model=args.model,
    )
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    vault_root = Path(args.vault).resolve()
    generated_root = vault_root / "_generated" / "sourcefolio"
    collections = tuple(args.collection or ())
    if not collections:
        print(
            "no --collection given: scanning the latest capture of every source; this can be large",
            file=sys.stderr,
        )
    report = ProjectFitRunner(
        packets=FileSystemSourcePacketRepository(archive_root),
        client=OpenAIChatClient(
            OpenAIChatConfig(
                base_url=config.base_url,
                api_key=config.api_key,
                model=config.model,
                max_tokens=getattr(args, "max_tokens", None),
            )
        ),
        cache=FileSystemLlmCache(derived_root, namespace=ProjectFitRunner.CACHE_NAMESPACE),
        index=FileSystemProjectFitIndex(derived_root),
        model=config.model,
        projects=projects,
        extractions=FileSystemExtractionRepository(derived_root),
        notes=FileSystemItemNoteStore(derived_root),
        generated_prefix=generated_root.relative_to(vault_root).as_posix(),
        progress=_project_fit_progress,
    ).run(
        ProjectFitQuery(
            collections=collections,
            limit=args.limit,
            refresh=args.refresh,
            dry_run=args.dry_run,
            max_ocr_kb=args.max_ocr_kb,
            concurrency=args.concurrency,
            batch_size=int(getattr(args, "batch_size", 1) or 1),
        )
    )
    note_paths: list[str] = []
    if report.notes:
        FileSystemProjectionStore(generated_root).replace_namespace(
            ProjectFitRunner.NAMESPACE,
            report.notes,
        )
        note_paths = [
            str(generated_root / ProjectFitRunner.NAMESPACE / note.path) for note in report.notes
        ]
    if report.dry_run:
        print(f"dry-run: {report.items_scanned} item(s) planned", file=sys.stderr)
        for position, (system_prompt, user_prompt) in enumerate(report.previews, start=1):
            print(f"--- preview {position} system ---", file=sys.stderr)
            print(system_prompt, file=sys.stderr)
            print(f"--- preview {position} user ---", file=sys.stderr)
            print(user_prompt, file=sys.stderr)
    output = {
        "collections": list(report.collections),
        "all_collections": report.all_collections,
        "model": report.model,
        "items_scanned": report.items_scanned,
        "processed": report.processed,
        "skipped_cached": report.skipped_cached,
        "failed": report.failed,
        "unmatched": report.unmatched,
        "per_project": dict(report.per_project),
        "dry_run": report.dry_run,
        "index_path": str(derived_root / "project-fit" / "index.json"),
        "note_paths": note_paths,
        "results": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "status": item.status,
                "error": item.error,
            }
            for item in report.results
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _aspect_fit(args: argparse.Namespace) -> int:
    config = resolve_llm_config(
        base_url=args.base_url,
        api_key=args.api_key,
        model=args.model,
    )
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    collections = tuple(args.collection or ())
    if not collections:
        print(
            "no --collection given: scanning the latest capture of every source; this can be large",
            file=sys.stderr,
        )
    report = AspectFitRunner(
        packets=FileSystemSourcePacketRepository(archive_root),
        client=OpenAIChatClient(
            OpenAIChatConfig(
                base_url=config.base_url,
                api_key=config.api_key,
                model=config.model,
                max_tokens=getattr(args, "max_tokens", None),
            )
        ),
        cache=FileSystemLlmCache(derived_root, namespace=AspectFitRunner.CACHE_NAMESPACE),
        index=FileSystemAspectFitIndex(derived_root),
        model=config.model,
        extractions=FileSystemExtractionRepository(derived_root),
        notes=FileSystemItemNoteStore(derived_root),
        progress=_project_fit_progress,
    ).run(
        AspectFitQuery(
            collections=collections,
            limit=args.limit,
            refresh=args.refresh,
            dry_run=args.dry_run,
            max_ocr_kb=args.max_ocr_kb,
            concurrency=args.concurrency,
            batch_size=int(getattr(args, "batch_size", 1) or 1),
        )
    )
    if report.dry_run:
        print(f"dry-run: {report.items_scanned} item(s) planned", file=sys.stderr)
        for position, (system_prompt, user_prompt) in enumerate(report.previews, start=1):
            print(f"--- preview {position} system ---", file=sys.stderr)
            print(system_prompt, file=sys.stderr)
            print(f"--- preview {position} user ---", file=sys.stderr)
            print(user_prompt, file=sys.stderr)
    output = {
        "collections": list(report.collections),
        "all_collections": report.all_collections,
        "model": report.model,
        "items_scanned": report.items_scanned,
        "processed": report.processed,
        "skipped_cached": report.skipped_cached,
        "failed": report.failed,
        "untagged": report.untagged,
        "per_aspect": dict(report.per_aspect),
        "dry_run": report.dry_run,
        "index_path": str(derived_root / "aspect-fit" / "index.json"),
        "results": [
            {
                "source_id": item.source_id,
                "capture_id": item.capture_id,
                "status": item.status,
                "error": item.error,
            }
            for item in report.results
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _resource_enrich(args: argparse.Namespace) -> int:
    config = resolve_llm_config(
        base_url=args.base_url,
        api_key=args.api_key,
        model=args.model,
    )
    derived_root = Path(args.derived_dir).resolve()
    if FileSystemRegistrySnapshotStore(derived_root).load_latest() is None:
        print("no registry snapshot: run sourcefolio registry-build first", file=sys.stderr)
    report = ResourceEnrichmentRunner(
        snapshots=FileSystemRegistrySnapshotStore(derived_root),
        routes=FileSystemRegistryRouteStore(derived_root),
        client=OpenAIChatClient(
            OpenAIChatConfig(
                base_url=config.base_url,
                api_key=config.api_key,
                model=config.model,
                max_tokens=getattr(args, "max_tokens", None),
            )
        ),
        cache=FileSystemLlmCache(derived_root, namespace=ResourceEnrichmentRunner.CACHE_NAMESPACE),
        index=FileSystemResourceEnrichmentIndex(derived_root),
        model=config.model,
        progress=_project_fit_progress,
    ).run(
        ResourceEnrichmentQuery(
            limit=args.limit,
            refresh=args.refresh,
            dry_run=args.dry_run,
            concurrency=args.concurrency,
            batch_size=int(getattr(args, "batch_size", 8) or 8),
        )
    )
    if report.dry_run:
        print(f"dry-run: {report.items_scanned} resource(s) planned", file=sys.stderr)
        for position, (system_prompt, user_prompt) in enumerate(report.previews, start=1):
            print(f"--- preview {position} system ---", file=sys.stderr)
            print(system_prompt, file=sys.stderr)
            print(f"--- preview {position} user ---", file=sys.stderr)
            print(user_prompt, file=sys.stderr)
    output = {
        "model": report.model,
        "snapshot_id": report.snapshot_id,
        "items_scanned": report.items_scanned,
        "processed": report.processed,
        "skipped_cached": report.skipped_cached,
        "failed": report.failed,
        "per_kind": dict(report.per_kind),
        "dry_run": report.dry_run,
        "index_path": str(derived_root / "resource-enrichment" / "index.json"),
        "results": [
            {
                "key": item.key,
                "status": item.status,
                "error": item.error,
            }
            for item in report.results
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _resource_library(args: argparse.Namespace) -> int:
    derived_root = Path(args.derived_dir).resolve()
    reader = _build_resource_reader(derived_root)
    resources = reader.all_resources()
    if args.kind:
        resources = tuple(record for record in resources if record.kind == args.kind.strip())
    output = {
        "enriched": reader.has_enrichment,
        "count": len(resources),
        "index_path": str(derived_root / "resource-enrichment" / "index.json"),
        "resources": [resource_record_view(record) for record in resources],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _registry_extract(args: argparse.Namespace) -> int:
    projects = _load_projects(Path(args.projects))
    if args.profiles:
        projects = _with_profiles(projects, Path(args.profiles).resolve())
    config = resolve_llm_config(
        base_url=args.base_url,
        api_key=args.api_key,
        model=args.model,
    )
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    report = RegistryExtractor(
        packets=FileSystemSourcePacketRepository(archive_root),
        artifacts=FileSystemArtifactStore(archive_root),
        extractions=FileSystemExtractionRepository(derived_root),
        client=OpenAIChatClient(
            OpenAIChatConfig(
                base_url=config.base_url,
                api_key=config.api_key,
                model=config.model,
                max_tokens=getattr(args, "max_tokens", None),
            )
        ),
        cache=FileSystemLlmCache(derived_root, "registry-llm"),
        routes=FileSystemRegistryRouteStore(derived_root),
        projects=projects,
        model=config.model,
        clock=lambda: datetime.now(UTC),
        progress=lambda line: print(line, file=sys.stderr),
        notes=FileSystemItemNoteStore(derived_root),
        visual_notes=FileSystemVisualNoteStore(derived_root),
    ).run(
        RegistryExtractQuery(
            projects=projects,
            project_ids=tuple(args.project or ()),
            collections=tuple(args.collection or ()),
            limit=args.limit,
            max_ocr_kb=args.max_ocr_kb,
            max_caption_kb=args.max_caption_kb,
            refresh=args.refresh,
            new_only=args.new,
            dry_run=args.dry_run,
            concurrency=args.concurrency,
            batch_size=int(getattr(args, "batch_size", 1) or 1),
        )
    )
    if report.dry_run:
        for position, (system_prompt, user_prompt) in enumerate(report.previews, start=1):
            print(f"PROMPT {position}", file=sys.stderr)
            print(system_prompt, file=sys.stderr)
            print(user_prompt, file=sys.stderr)
    output = {
        "projects": list(report.projects),
        "model": report.model,
        "items_scanned": report.items_scanned,
        "routes_processed": report.routes_processed,
        "skipped_cached": report.skipped_cached,
        "failed": report.failed,
        "verdicts": report.verdicts,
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
    if args.report and not args.dry_run:
        report_path = Path(args.report).resolve()
        data = (
            json.dumps(report_to_dict(report), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        write_immutable_bytes(report_path, data)
        output["report_path"] = str(report_path)
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


def _registry_build(args: argparse.Namespace) -> int:
    projects = _load_projects(Path(args.projects))
    derived_root = Path(args.derived_dir).resolve()
    notes = FileSystemHumanNoteStore(Path(args.vault).resolve() / "candidates")
    reader = CandidateDecisionReader(notes=notes)
    archive_root = Path(args.archive_dir).resolve()
    latest_captures: Mapping[str, str] | None = None
    if archive_root.is_dir():
        latest_captures = {
            source_id: packet.capture_id
            for source_id, packet in latest_capture_per_source(
                FileSystemSourcePacketRepository(archive_root).iter_packets()
            ).items()
        }
    report = RegistryBuilder(
        routes=FileSystemRegistryRouteStore(derived_root),
        snapshots=FileSystemRegistrySnapshotStore(derived_root),
        projects={project.id: project.name for project in projects},
        decisions=reader.iter_decisions(),
        merges=reader.merges(),
        latest_captures=latest_captures,
    ).run(RegistryBuildQuery(dry_run=args.dry_run))
    output: dict[str, object] = {
        "snapshot_id": report.snapshot_id,
        "snapshot_path": report.snapshot_path,
        "latest_path": report.latest_path,
        "candidates": report.candidates,
        "mentions": report.mentions,
        "projects": report.projects,
        "merged": report.merged,
        "stale_decided": report.stale_decided,
        "dropped": report.dropped,
        "dry_run": report.dry_run,
        "routes_ignored": report.routes_ignored,
        "unrouted_captures": len(report.unrouted_captures),
    }
    if args.show_unrouted:
        output["unrouted_capture_ids"] = list(report.unrouted_captures)
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _registry_queue(args: argparse.Namespace) -> int:
    derived_root = Path(args.derived_dir).resolve()
    vault_root = Path(args.vault).resolve()
    builder = _registry_queue_builder(
        projects_path=Path(args.projects),
        derived_root=derived_root,
        vault_root=vault_root,
        archive_root=Path(args.archive_dir).resolve(),
    )
    queue = builder.build(
        project_ids=tuple(args.project or ()),
        status=DecisionStatus(args.status) if args.status else None,
        limit=args.limit,
        min_fit=FitLevel(args.min_fit) if args.min_fit else None,
    )
    documents = RegistryViewProjection(generated_prefix="_generated/sourcefolio").render(queue)
    if not args.dry_run:
        FileSystemProjectionStore(vault_root / "_generated" / "sourcefolio").replace_namespace(
            RegistryViewProjection.NAMESPACE,
            documents,
        )
    if args.format == "markdown":
        print("\n".join(document.content for document in documents), end="")
    else:
        print(json.dumps(registry_view(queue), ensure_ascii=False, indent=2))
    return 0


def _candidate_decide(args: argparse.Namespace) -> int:
    derived_root = Path(args.derived_dir).resolve()
    vault_root = Path(args.vault).resolve()
    notes = FileSystemHumanNoteStore(vault_root / "candidates")
    reader = CandidateDecisionReader(notes=notes)
    snapshot = FileSystemRegistrySnapshotStore(derived_root).load_latest()
    identity: tuple[str, str, CandidateKind, str] | None = None
    if snapshot is not None:
        candidate = next(
            (item for item in snapshot.candidates if item.candidate_id == args.candidate_id),
            None,
        )
        if candidate is not None:
            identity = (candidate.project_id, candidate.key, candidate.kind, candidate.title)
    if identity is None:
        decision = next(
            (item for item in reader.iter_decisions() if item.candidate_id == args.candidate_id),
            None,
        )
        if decision is not None:
            identity = (decision.project_id, decision.key, decision.kind, decision.title)
    if identity is None:
        print(json.dumps({"error": "unknown candidate_id"}, ensure_ascii=False), file=sys.stderr)
        return 1
    project_id, key, kind, title = identity
    result = CandidateDecisionWriter(
        notes=notes,
        clock=lambda: datetime.now(UTC),
    ).set(
        candidate_id=args.candidate_id,
        project_id=project_id,
        key=key,
        kind=kind,
        title=title,
        status=DecisionStatus(args.status),
        rationale=args.rationale or "",
        approved_by=args.approved_by,
        merge_into=args.merge_into,
        outcome=args.outcome,
    )
    output = {
        "note": str(vault_root / "candidates" / result.note),
        "created": result.created,
        "applied": result.applied,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _refresh(args: argparse.Namespace) -> int:
    plan: list[tuple[str, Callable[[argparse.Namespace], int], argparse.Namespace]] = []
    if args.capture:
        plan.append(
            (
                "import-collections",
                _import_collections,
                argparse.Namespace(
                    file=args.capture,
                    limit=None,
                    archive_dir=args.archive_dir,
                    control_db=args.control_db,
                    concurrency=args.concurrency,
                ),
            )
        )
    if args.fit:
        plan.append(
            (
                "project-fit",
                _project_fit,
                argparse.Namespace(
                    projects=args.projects,
                    profiles=args.profiles,
                    base_url=args.base_url,
                    api_key=args.api_key,
                    model=args.model,
                    archive_dir=args.archive_dir,
                    derived_dir=args.derived_dir,
                    vault=args.vault,
                    collection=args.collection,
                    limit=args.limit,
                    max_ocr_kb=args.max_ocr_kb,
                    refresh=args.refresh,
                    dry_run=args.dry_run,
                    concurrency=4,
                ),
            )
        )
    if args.registry:
        plan.append(
            (
                "registry-extract",
                _registry_extract,
                argparse.Namespace(
                    projects=args.projects,
                    profiles=args.profiles or "data/vault/projects",
                    base_url=args.base_url,
                    api_key=args.api_key,
                    model=args.model,
                    archive_dir=args.archive_dir,
                    derived_dir=args.derived_dir,
                    project=None,
                    collection=args.collection,
                    limit=args.limit,
                    max_ocr_kb=args.max_ocr_kb,
                    max_caption_kb=20,
                    new=True,
                    refresh=args.refresh,
                    report=None,
                    dry_run=args.dry_run,
                    concurrency=4,
                ),
            )
        )
    plan.append(
        (
            "registry-build",
            _registry_build,
            argparse.Namespace(
                projects=args.projects,
                archive_dir=args.archive_dir,
                derived_dir=args.derived_dir,
                vault=args.vault,
                dry_run=args.dry_run,
                show_unrouted=False,
            ),
        )
    )
    plan.append(
        (
            "project-obsidian",
            _project_obsidian,
            argparse.Namespace(
                archive_dir=args.archive_dir,
                derived_dir=args.derived_dir,
                vault=args.vault,
                projects=args.projects,
                scaffold_ideas=args.scaffold_ideas,
            ),
        )
    )
    plan.append(
        (
            "context",
            _context,
            argparse.Namespace(
                archive_dir=args.archive_dir,
                derived_dir=args.derived_dir,
                vault=args.vault,
                projects=args.projects,
                context_format="json",
            ),
        )
    )
    plan.append(
        (
            "render-ui",
            _render_ui,
            argparse.Namespace(
                archive_dir=args.archive_dir,
                derived_dir=args.derived_dir,
                vault=args.vault,
                projects=args.projects,
                limit=None,
                open=False,
            ),
        )
    )
    steps: list[dict[str, object]] = []
    failed = False
    for name, handler, namespace in plan:
        buffer = io.StringIO()
        try:
            with redirect_stdout(buffer):
                code = handler(namespace)
        except (OSError, ValueError, ValidationError, ImmutableStoreConflict) as exc:
            steps.append({"step": name, "error": str(exc)})
            failed = True
            continue
        captured = buffer.getvalue()
        try:
            parsed = json.loads(captured) if captured.strip() else None
        except json.JSONDecodeError:
            parsed = None
        steps.append({"step": name, "exit": code, "output": parsed})
        if code != 0:
            failed = True
    print(json.dumps({"steps": steps}, ensure_ascii=False, indent=2))
    return 1 if failed else 0


def _evidence_pack(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    artifacts = FileSystemArtifactStore(archive_root)
    builder = EvidencePackBuilder(
        packets=FileSystemSourcePacketRepository(archive_root),
        artifacts=artifacts,
        artifact_locator=artifacts,
        extractions=FileSystemExtractionRepository(Path(args.derived_dir).resolve()),
        max_text_artifact_bytes=args.max_text_kb * 1024,
    )
    pack = builder.build(
        args.query,
        limit=args.limit,
        collection=args.collection,
        kind=SourceKind(args.kind) if args.kind else None,
        status=CaptureStatus(args.status) if args.status else None,
        excerpt_limit=args.excerpt_limit,
    )
    if args.pack_format == "markdown":
        print(render_evidence_pack_markdown(pack, artifact_locator=artifacts))
    else:
        print(
            json.dumps(
                evidence_pack_to_dict(pack, artifact_locator=artifacts),
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0


_MAX_ASK_REGISTRY_LINES = 20


def _ask(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    vault_root = Path(args.vault).resolve()
    artifacts = FileSystemArtifactStore(archive_root)
    builder = EvidencePackBuilder(
        packets=FileSystemSourcePacketRepository(archive_root),
        artifacts=artifacts,
        artifact_locator=artifacts,
        extractions=FileSystemExtractionRepository(derived_root),
        max_text_artifact_bytes=args.max_text_kb * 1024,
    )
    project_context: str | None = None
    if args.project:
        projects = _with_profiles(_load_projects(Path(args.projects)), vault_root / "projects")
        match = next((p for p in projects if p.id == args.project), None)
        if match is None:
            raise ValueError(f"unknown project: {args.project}")
        project_context = f"{match.name} ({match.id}): {match.description}"
        if match.profile.strip():
            project_context += f"\n{match.profile.strip()}"
    client, model, llm_error = _optional_chat_client(
        disabled=args.no_llm,
        base_url=args.base_url,
        api_key=args.api_key,
        model=args.model,
    )
    registry_builder = _registry_queue_builder(
        projects_path=Path(args.projects),
        derived_root=derived_root,
        vault_root=vault_root,
        archive_root=archive_root,
    )

    def registry_context() -> str:
        queue = registry_builder.build(project_ids=(args.project,) if args.project else ())
        decided = [
            (project.project_id, candidate)
            for project in queue.projects
            for candidate in project.candidates
            if candidate.status != DecisionStatus.INBOX.value
        ]
        lines: list[str] = []
        for project_id, candidate in decided[:_MAX_ASK_REGISTRY_LINES]:
            line = f"- [{project_id}] {candidate.title}: {candidate.status}"
            if candidate.outcome:
                line += f" - {candidate.outcome}"
            lines.append(line)
        return "\n".join(lines)

    runner = AskRunner(
        pack_builder=builder,
        client=client,
        cache=FileSystemLlmCache(derived_root, namespace=AskRunner.CACHE_NAMESPACE),
        model=model,
        registry_context=registry_context,
    )
    query = AskQuery(
        query=args.query,
        project=args.project,
        limit=args.limit,
        excerpt_limit=args.excerpt_limit,
        no_llm=args.no_llm,
        collection=args.collection,
        kind=SourceKind(args.kind) if args.kind else None,
        status=CaptureStatus(args.status) if args.status else None,
    )
    report = runner.run(query, project_context=project_context)
    if llm_error is not None:
        report = replace(
            report,
            status="degraded",
            limitations=(
                *report.limitations,
                f"LLM synthesis failed: {llm_error}; retrieval excerpt list returned instead.",
            ),
        )
    document = render_ask_note(report)
    answers_root = vault_root / "_generated" / "sourcefolio" / "answers"
    note_path = answers_root / document.path
    write_immutable_bytes(note_path, document.content.encode("utf-8"))
    if args.ask_format == "markdown":
        print(document.content)
    else:
        output = ask_to_dict(report)
        output["note_path"] = str(note_path)
        print(json.dumps(output, ensure_ascii=False, indent=2))
    return 1 if report.status == "degraded" else 0


def _evidence_pack_verify(args: argparse.Namespace) -> int:
    pack = EvidencePackDocument.model_validate_json(Path(args.pack).read_bytes())
    report = EvidencePackVerifier(
        packets=FileSystemSourcePacketRepository(Path(args.archive_dir).resolve()),
        artifacts=FileSystemArtifactStore(Path(args.archive_dir).resolve()),
        extractions=FileSystemExtractionRepository(Path(args.derived_dir).resolve()),
    ).verify(pack, verify_bytes=args.verify_bytes)
    if args.output:
        output_path = Path(args.output).resolve()
        data = (
            json.dumps(
                report.model_dump(mode="json"),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        write_immutable_bytes(output_path, data)
    print(json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2))
    return 0 if report.ok else 1


def _search(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    index = SearchIndexBuilder(
        packets=FileSystemSourcePacketRepository(archive_root),
        artifacts=FileSystemArtifactStore(archive_root),
        extractions=FileSystemExtractionRepository(Path(args.derived_dir).resolve()),
        max_text_artifact_bytes=args.max_text_kb * 1024,
    ).build()
    project_filter = None
    if args.project:
        reader = _build_classification_reader(
            projects_path=Path(args.projects),
            derived_root=Path(args.derived_dir).resolve(),
            packets_repository=FileSystemSourcePacketRepository(archive_root),
        )
        allowed = reader.source_ids_for_project(args.project, min_fit=args.min_fit)
        project_filter = allowed.__contains__
    aspect_filter = None
    aspect_allowed: frozenset[str] | None = None
    if args.aspect:
        aspect_reader = _build_aspect_reader(Path(args.derived_dir).resolve())
        aspect_allowed = aspect_reader.source_ids_for_aspect(
            args.aspect,
            min_confidence=args.min_confidence,
        )
        aspect_filter = aspect_allowed.__contains__
    results = index.search(
        args.query,
        limit=args.limit,
        collection=args.collection,
        kind=SourceKind(args.kind) if args.kind else None,
        status=CaptureStatus(args.status) if args.status else None,
        project_filter=project_filter,
        aspect_filter=aspect_filter,
    )
    output = {
        "query": args.query,
        "count": len(results),
        "results": [
            {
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
            }
            for result in results
        ],
    }
    if args.project:
        output["project"] = args.project
        output["project_sources"] = len(allowed)
    if args.aspect:
        output["aspect"] = args.aspect
        output["aspect_sources"] = len(aspect_allowed or frozenset())
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _classify_coverage(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    packets_repository = FileSystemSourcePacketRepository(archive_root)
    reader = _build_classification_reader(
        projects_path=Path(args.projects),
        derived_root=Path(args.derived_dir).resolve(),
        packets_repository=packets_repository,
    )
    latest = latest_capture_per_source(packets_repository.iter_packets())
    coverage = reader.coverage(sorted(latest))
    output = asdict(coverage)
    output["projects_file"] = str(Path(args.projects))
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _aspect_coverage(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    packets_repository = FileSystemSourcePacketRepository(archive_root)
    reader = _build_aspect_reader(Path(args.derived_dir).resolve())
    latest = latest_capture_per_source(packets_repository.iter_packets())
    coverage = reader.coverage(sorted(latest))
    output = asdict(coverage)
    output["index_path"] = str(Path(args.derived_dir).resolve() / "aspect-fit" / "index.json")
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _search_evaluate(args: argparse.Namespace) -> int:
    archive_root = Path(args.archive_dir).resolve()
    evaluation_set = SearchEvaluationSet.model_validate_json(Path(args.queries).read_bytes())
    index = SearchIndexBuilder(
        packets=FileSystemSourcePacketRepository(archive_root),
        artifacts=FileSystemArtifactStore(archive_root),
        extractions=FileSystemExtractionRepository(Path(args.derived_dir).resolve()),
        max_text_artifact_bytes=args.max_text_kb * 1024,
    ).build()
    report = SearchEvaluator(index).evaluate(evaluation_set)
    output = {
        "schema_version": "search-evaluation-report/v1",
        "query_count": report.query_count,
        "hit_rate": report.hit_rate,
        "mean_reciprocal_rank": report.mean_reciprocal_rank,
        "mean_recall": report.mean_recall,
        "mean_precision_at_k": report.mean_precision_at_k,
        "queries": [
            {
                "query": evaluation.specification.query,
                "k": evaluation.specification.k,
                "collection": evaluation.specification.collection,
                "kind": evaluation.specification.kind,
                "status": evaluation.specification.status,
                "notes": evaluation.specification.notes,
                "relevant_source_ids": list(evaluation.specification.relevant_source_ids),
                "relevant_capture_ids": list(evaluation.specification.relevant_capture_ids),
                "relevant_external_ids": list(evaluation.specification.relevant_external_ids),
                "retrieved_count": evaluation.retrieved_count,
                "relevant_retrieved": evaluation.relevant_retrieved,
                "found_labels": evaluation.found_labels,
                "first_relevant_rank": evaluation.first_relevant_rank,
                "hit": evaluation.hit,
                "recall": evaluation.recall,
                "precision_at_k": evaluation.precision_at_k,
                "reciprocal_rank": evaluation.reciprocal_rank,
                "results": [
                    {
                        "rank": result.rank,
                        "relevant": result.relevant,
                        "source_id": result.result.source_id,
                        "capture_id": result.result.capture_id,
                        "external_id": result.result.external_id,
                        "title": result.result.title,
                        "relevance_score": result.result.score,
                        "snippet": result.result.snippet,
                    }
                    for result in evaluation.results
                ],
            }
            for evaluation in report.queries
        ],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _export_schema(args: argparse.Namespace) -> int:
    models: dict[str, type[BaseModel]] = {
        "source-packet": SourcePacket,
        "evidence-item": EvidenceItem,
        "capture-task": CaptureTask,
        "search-evaluation": SearchEvaluationSet,
        "extraction-record": ExtractionRecord,
        "evidence-pack": EvidencePackDocument,
        "evidence-pack-integrity": EvidencePackIntegrityReport,
        "ocr-backlog-report": OcrBacklogReportDocument,
        "ocr-evaluation": OcrEvaluationSet,
        "ocr-evaluation-report": OcrEvaluationReport,
        "collection-capture": CollectionCaptureDocument,
        "registry-route": RegistryRoute,
        "candidate-record": Candidate,
        "registry-snapshot": RegistrySnapshot,
        "candidate-decision": CandidateDecision,
        "visual-note": VisualNote,
    }
    schema = models[args.contract].model_json_schema()
    print(json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _add_tiktok_export_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("export", help="path to TikTok JSON or TXT export")
    command.add_argument("--format", dest="file_format", choices=("json", "txt"))
    command.add_argument(
        "--export-timezone",
        help="timezone for naive export dates, for example Europe/Moscow",
    )
    command.add_argument("--limit", type=int, help="process at most N unique tasks")


def _add_ocr_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("--archive-dir", default="data/archive")
    command.add_argument("--derived-dir", default="data/derived")
    command.add_argument("--executable", default="tesseract")
    command.add_argument("--temp-dir", default="data/tmp/tesseract")
    command.add_argument("--tessdata-dir")
    command.add_argument("--language", default="eng+rus")
    command.add_argument("--psm", type=int, default=3)
    command.add_argument("--timeout", type=float, default=60)
    command.add_argument("--max-input-mb", type=int, default=50)
    command.add_argument("--max-output-kb", type=int, default=1024)
    command.add_argument("--min-free-mb", type=int, default=64)
    command.add_argument("--concurrency", type=int, default=2)
    command.add_argument(
        "--report",
        help="write an immutable ocr-backlog-report/v1 JSON; use a new path per run",
    )


def _visual_note(args: argparse.Namespace) -> int:
    config = resolve_llm_config(
        base_url=args.base_url,
        api_key=args.api_key,
        model=args.model,
    )
    archive_root = Path(args.archive_dir).resolve()
    derived_root = Path(args.derived_dir).resolve()
    collections = tuple(args.collection or ())
    if not collections:
        print(
            "no --collection given: reading frames of every video source; this can be large",
            file=sys.stderr,
        )
    report = VisualNoteRunner(
        packets=FileSystemSourcePacketRepository(archive_root),
        artifacts=FileSystemArtifactStore(archive_root),
        frames=FfmpegFrameExtractor(
            FfmpegFrameConfig(
                executable=args.ffmpeg,
                temp_root=Path(args.temp_dir).resolve(),
            )
        ),
        vision=OpenAIVisionClient(
            OpenAIVisionConfig(
                base_url=config.base_url,
                api_key=config.api_key,
                model=config.model,
                max_tokens=args.max_tokens,
            )
        ),
        notes=FileSystemVisualNoteStore(derived_root),
        model=config.model,
        fallback_vision=(
            OpenAIVisionClient(
                OpenAIVisionConfig(
                    base_url=config.base_url,
                    api_key=config.api_key,
                    model=args.fallback_model,
                    max_tokens=args.max_tokens,
                )
            )
            if args.fallback_model
            else None
        ),
        fallback_model=args.fallback_model,
        extractions=FileSystemExtractionRepository(derived_root),
        progress=_item_note_progress,
    ).run(
        VisualNoteQuery(
            collections=collections,
            source_ids=tuple(args.source_id or ()),
            limit=args.limit,
            interval_seconds=args.interval,
            max_frames=args.max_frames,
            concurrency=args.concurrency,
            refresh=args.refresh,
            dry_run=args.dry_run,
        )
    )
    if report.dry_run:
        for position, (system_prompt, user_prompt) in enumerate(report.previews, start=1):
            print(f"PROMPT {position}", file=sys.stderr)
            print(system_prompt, file=sys.stderr)
            print(user_prompt, file=sys.stderr)
    print(json.dumps(visual_note_to_dict(report), ensure_ascii=False, indent=2, sort_keys=True))
    return 1 if report.failed else 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sourcefolio")
    subcommands = parser.add_subparsers(dest="command", required=True)

    archive = subcommands.add_parser(
        "archive-capture",
        help="archive one local capture manifest",
    )
    archive.add_argument("manifest", help="path to capture-manifest/v1 JSON")
    archive.add_argument(
        "--archive-dir",
        default="data/archive",
        help="immutable archive root (default: data/archive)",
    )
    archive.set_defaults(handler=_archive_capture)

    audit = subcommands.add_parser(
        "archive-audit",
        help="verify artifact references and optionally hash all archived bytes",
    )
    audit.add_argument("--archive-dir", default="data/archive")
    audit.add_argument("--verify-bytes", action="store_true")
    audit.add_argument("--max-issues", type=int, default=100)
    audit.set_defaults(handler=_archive_audit)

    capture_report = subcommands.add_parser(
        "capture-report",
        help="report capture status, retries, durations, and recent failures",
    )
    capture_report.add_argument("--control-db", default="data/control/capture.sqlite3")
    capture_report.add_argument(
        "--format", dest="report_format", choices=("json", "markdown"), default="json"
    )
    capture_report.add_argument("--stale-after-seconds", type=float, default=3600)
    capture_report.add_argument("--recent-errors", type=int, default=20)
    capture_report.set_defaults(handler=_capture_report)

    doctor = subcommands.add_parser(
        "doctor",
        help="report which tools, extras and data paths the pipeline can use",
    )
    doctor.add_argument("--archive-dir", default="data/archive")
    doctor.add_argument("--derived-dir", default="data/derived")
    doctor.add_argument("--vault", default="data/vault")
    doctor.add_argument("--projects", default="data/projects.json")
    doctor.add_argument("--llm-config", default="data/llm.json")
    doctor.add_argument("--language", default="eng+rus")
    doctor.add_argument(
        "--format", dest="report_format", choices=("json", "markdown"), default="json"
    )
    doctor.set_defaults(handler=_doctor)

    item_note = subcommands.add_parser(
        "item-note",
        help="describe each saved item and tag it for the knowledge base",
    )
    item_note.add_argument("--archive-dir", default="data/archive")
    item_note.add_argument("--derived-dir", default="data/derived")
    item_note.add_argument("--collection", action="append")
    item_note.add_argument("--source-id", action="append")
    item_note.add_argument("--limit", type=int)
    item_note.add_argument("--max-ocr-kb", type=int, default=20)
    item_note.add_argument("--concurrency", type=int, default=4)
    item_note.add_argument("--batch-size", type=int, default=1)
    item_note.add_argument("--max-tokens", type=int)
    item_note.add_argument("--refresh", action="store_true")
    item_note.add_argument("--dry-run", action="store_true")
    item_note.add_argument("--report")
    item_note.add_argument("--base-url")
    item_note.add_argument("--api-key")
    item_note.add_argument("--model")
    item_note.set_defaults(handler=_item_note)

    visual_note = subcommands.add_parser(
        "visual-note",
        help="read layout, components and typography from video frames",
    )
    visual_note.add_argument("--archive-dir", default="data/archive")
    visual_note.add_argument("--derived-dir", default="data/derived")
    visual_note.add_argument("--collection", action="append")
    visual_note.add_argument("--source-id", action="append")
    visual_note.add_argument("--limit", type=int)
    visual_note.add_argument("--interval", type=float, default=5.0)
    visual_note.add_argument("--max-frames", type=int, default=8)
    visual_note.add_argument("--concurrency", type=int, default=2)
    visual_note.add_argument("--refresh", action="store_true")
    visual_note.add_argument("--dry-run", action="store_true")
    visual_note.add_argument("--ffmpeg", default="ffmpeg")
    visual_note.add_argument("--temp-dir", default="data/tmp/frames")
    visual_note.add_argument("--base-url")
    visual_note.add_argument("--api-key")
    visual_note.add_argument("--model")
    visual_note.add_argument("--max-tokens", type=int, default=1500)
    visual_note.add_argument("--fallback-model")
    visual_note.set_defaults(handler=_visual_note)

    inspect = subcommands.add_parser(
        "tiktok-inspect",
        help="stream and inspect a TikTok favorites export without writing data",
    )
    _add_tiktok_export_arguments(inspect)
    inspect.set_defaults(handler=_tiktok_inspect)

    tiktok_import = subcommands.add_parser(
        "tiktok-import",
        help="archive TikTok saved-item metadata with resumable bounded workers",
    )
    _add_tiktok_export_arguments(tiktok_import)
    tiktok_import.add_argument("--archive-dir", default="data/archive")
    tiktok_import.add_argument("--control-db", default="data/control/capture.sqlite3")
    tiktok_import.add_argument("--concurrency", type=int, default=4)
    tiktok_import.add_argument("--max-attempts", type=int, default=3)
    tiktok_import.set_defaults(handler=_tiktok_import)

    download = subcommands.add_parser(
        "tiktok-download",
        help="capture TikTok videos through yt-dlp with bounded resumable workers",
    )
    _add_tiktok_export_arguments(download)
    download.add_argument("--archive-dir", default="data/archive")
    download.add_argument("--control-db", default="data/control/capture.sqlite3")
    download.add_argument("--concurrency", type=int, default=4)
    download.add_argument("--max-attempts", type=int, default=3)
    download.add_argument("--executable", default="yt-dlp")
    download.add_argument("--temp-dir", default="data/tmp/yt-dlp")
    download.add_argument("--format-selector", default="best")
    download.add_argument("--site-limit", type=int, default=2)
    download.add_argument("--timeout", type=float, default=300)
    download.add_argument("--socket-timeout", type=int, default=30)
    download.add_argument("--max-file-mb", type=int, default=2048)
    download.add_argument("--min-free-mb", type=int, default=512)
    download.add_argument("--no-captions", action="store_true")
    download.set_defaults(handler=_tiktok_download)

    slides = subcommands.add_parser(
        "tiktok-slides",
        help="resolve only TikTok slideshows through gallery-dl with inventory checks",
    )
    _add_tiktok_export_arguments(slides)
    slides.add_argument("--archive-dir", default="data/archive")
    slides.add_argument("--control-db", default="data/control/capture.sqlite3")
    slides.add_argument("--concurrency", type=int, default=4)
    slides.add_argument("--max-attempts", type=int, default=3)
    slides.add_argument("--executable", default="gallery-dl")
    slides.add_argument("--temp-dir", default="data/tmp/gallery-dl")
    slides.add_argument("--site-limit", type=int, default=2)
    slides.add_argument("--timeout", type=float, default=300)
    slides.add_argument("--socket-timeout", type=float, default=30)
    slides.add_argument("--max-slides", type=int, default=50)
    slides.add_argument("--max-slide-mb", type=int, default=50)
    slides.add_argument("--max-total-mb", type=int, default=500)
    slides.add_argument("--min-free-mb", type=int, default=512)
    slides.set_defaults(handler=_tiktok_slides)

    import_collections = subcommands.add_parser(
        "import-collections",
        help="archive collection-capture/v1 metadata with resumable bounded workers",
    )
    import_collections.add_argument("file", help="path to collection-capture/v1 JSON")
    import_collections.add_argument("--archive-dir", default="data/archive")
    import_collections.add_argument("--control-db", default="data/control/capture.sqlite3")
    import_collections.add_argument("--concurrency", type=int, default=4)
    import_collections.add_argument("--limit", type=int, help="process at most N unique tasks")
    import_collections.set_defaults(handler=_import_collections)

    fetch_slides = subcommands.add_parser(
        "fetch-slides",
        help="download slideshow images for a collection and archive them as image artifacts",
    )
    fetch_slides.add_argument("--collection", required=True)
    fetch_slides.add_argument("--archive-dir", default="data/archive")
    fetch_slides.add_argument("--control-db", default="data/control/capture.sqlite3")
    fetch_slides.add_argument("--limit", type=int, help="process at most N sources")
    fetch_slides.add_argument(
        "--max-slides",
        type=int,
        default=50,
        help="download at most N images in total across the run",
    )
    fetch_slides.add_argument(
        "--max-mb",
        type=int,
        default=20,
        help="per-image byte limit in MiB",
    )
    fetch_slides.add_argument(
        "--executable",
        default="gallery-dl",
        help="gallery-dl executable used to resolve fresh image URLs",
    )
    fetch_slides.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="gallery-dl URL resolution timeout in seconds",
    )
    fetch_slides.set_defaults(handler=_fetch_slides)

    fetch_covers = subcommands.add_parser(
        "fetch-covers",
        help="backfill one preview image per archived source",
    )
    fetch_covers.add_argument("--archive-dir", default="data/archive")
    fetch_covers.add_argument(
        "--collection",
        action="append",
        default=[],
        help="only sources in this collection; repeat for several collections",
    )
    fetch_covers.add_argument(
        "--kind",
        action="append",
        choices=tuple(item.value for item in (SourceKind.VIDEO, SourceKind.SLIDESHOW)),
        help="source kind to backfill; repeat to restrict the set",
    )
    fetch_covers.add_argument("--limit", type=int, help="process at most N sources")
    fetch_covers.add_argument("--concurrency", type=int, default=2)
    fetch_covers.add_argument("--site-limit", type=int, default=2)
    fetch_covers.add_argument("--temp-dir", default="data/tmp/covers")
    fetch_covers.add_argument("--yt-dlp", default="yt-dlp")
    fetch_covers.add_argument("--gallery-dl", default="gallery-dl")
    fetch_covers.add_argument("--impersonate", default="chrome")
    fetch_covers.add_argument("--timeout", type=float, default=300)
    fetch_covers.add_argument("--socket-timeout", type=int, default=30)
    fetch_covers.add_argument("--max-mb", type=int, default=200)
    fetch_covers.add_argument("--min-free-mb", type=int, default=512)
    fetch_covers.add_argument(
        "--include-existing",
        action="store_true",
        help="also backfill sources that already have an image artifact",
    )
    fetch_covers.add_argument(
        "--source-id",
        action="append",
        help="only this source id; repeat to restrict the set",
    )
    fetch_covers.set_defaults(handler=_fetch_covers)

    fetch_media = subcommands.add_parser(
        "fetch-media",
        help="download full media (video, audio, slides) for archived sources",
    )
    fetch_media.add_argument("--archive-dir", default="data/archive")
    fetch_media.add_argument(
        "--collection",
        action="append",
        default=[],
        help="only sources in this collection; repeat for several collections",
    )
    fetch_media.add_argument(
        "--kind",
        action="append",
        choices=tuple(item.value for item in (SourceKind.VIDEO, SourceKind.SLIDESHOW)),
        help="source kind to download; repeat to restrict the set",
    )
    fetch_media.add_argument("--source-id", action="append")
    fetch_media.add_argument("--limit", type=int, help="process at most N sources")
    fetch_media.add_argument("--concurrency", type=int, default=2)
    fetch_media.add_argument("--site-limit", type=int, default=2)
    fetch_media.add_argument("--temp-dir", default="data/tmp/media")
    fetch_media.add_argument("--yt-dlp", default="yt-dlp")
    fetch_media.add_argument("--gallery-dl", default="gallery-dl")
    fetch_media.add_argument("--impersonate", default="chrome")
    fetch_media.add_argument(
        "--video-format",
        default="bv*[height<=1024]+ba/b",
        help="yt-dlp format selector; the default caps resolution to keep the archive small",
    )
    fetch_media.add_argument("--timeout", type=float, default=600)
    fetch_media.add_argument("--socket-timeout", type=int, default=30)
    fetch_media.add_argument("--max-mb", type=int, default=300)
    fetch_media.add_argument("--min-free-mb", type=int, default=1024)
    fetch_media.add_argument("--dry-run", action="store_true")
    fetch_media.set_defaults(handler=_fetch_covers, full_media=True, include_existing=False)

    transcribe = subcommands.add_parser(
        "transcribe",
        help="transcribe archived media into timestamped ASR derived text",
    )
    transcribe.add_argument("--archive-dir", default="data/archive")
    transcribe.add_argument("--derived-dir", default="data/derived")
    transcribe.add_argument("--collection", action="append")
    transcribe.add_argument("--source-id", action="append")
    transcribe.add_argument("--limit", type=int)
    transcribe.add_argument("--model", default="small")
    transcribe.add_argument("--device", default="auto")
    transcribe.add_argument("--compute-type", default="auto")
    transcribe.add_argument("--cpu-threads", type=int, default=0)
    transcribe.add_argument("--num-workers", type=int, default=1)
    transcribe.add_argument("--batch-size", type=int, default=8)
    transcribe.add_argument(
        "--refresh",
        action="store_true",
        help="re-transcribe captures that already have asr_text records",
    )
    transcribe.add_argument("--language")
    transcribe.add_argument("--temp-dir", default="data/tmp/asr")
    transcribe.add_argument("--max-mb", type=int, default=512)
    transcribe.set_defaults(handler=_transcribe)

    frames_ocr = subcommands.add_parser(
        "frames-ocr",
        help="OCR sampled video frames into timestamped derived text",
    )
    frames_ocr.add_argument("--collection", action="append")
    frames_ocr.add_argument("--source-id", action="append")
    frames_ocr.add_argument("--limit", type=int)
    frames_ocr.add_argument("--interval", type=float, default=5.0)
    frames_ocr.add_argument("--max-frames", type=int, default=12)
    frames_ocr.add_argument("--ffmpeg", default="ffmpeg")
    frames_ocr.add_argument("--frames-temp-dir", default="data/tmp/frames")
    frames_ocr.add_argument("--ffmpeg-timeout", type=float, default=180)
    frames_ocr.add_argument("--frame-max-mb", type=int, default=8)
    frames_ocr.add_argument("--video-max-mb", type=int, default=512)
    _add_ocr_arguments(frames_ocr)
    frames_ocr.set_defaults(handler=_frames_ocr)

    ocr = subcommands.add_parser(
        "ocr-capture",
        help="extract searchable text from original images in one capture",
    )
    ocr.add_argument("capture_id")
    _add_ocr_arguments(ocr)
    ocr.add_argument("--limit", type=int, default=50)
    ocr.set_defaults(handler=_ocr_capture)

    backlog = subcommands.add_parser(
        "ocr-backlog",
        help="run bounded resumable OCR over filtered archived captures",
    )
    _add_ocr_arguments(backlog)
    backlog.add_argument("--capture-limit", type=int, default=10)
    backlog.add_argument("--slide-limit", type=int, default=100)
    backlog.add_argument("--collection")
    backlog.add_argument("--kind", choices=tuple(item.value for item in SourceKind))
    backlog.add_argument("--status", choices=tuple(item.value for item in CaptureStatus))
    backlog.add_argument(
        "--all-captures",
        action="store_true",
        help="include superseded captures instead of latest per source",
    )
    backlog.set_defaults(handler=_ocr_backlog)

    evaluate_ocr = subcommands.add_parser(
        "ocr-evaluate",
        help="score golden OCR samples and classify failed or missing records",
    )
    evaluate_ocr.add_argument("samples", help="path to ocr-evaluation/v1 JSON")
    evaluate_ocr.add_argument("--derived-dir", default="data/derived")
    evaluate_ocr.add_argument(
        "--batch-report",
        action="append",
        default=[],
        help="saved ocr-backlog-report/v1 JSON; repeat for resume history",
    )
    evaluate_ocr.add_argument("--max-text-chars", type=int, default=20_000)
    evaluate_ocr.add_argument("--output", help="write an immutable evaluation JSON report")
    evaluate_ocr.set_defaults(handler=_ocr_evaluate)

    project = subcommands.add_parser(
        "project-obsidian",
        help="rebuild generated Obsidian source cards from canonical packets",
    )
    project.add_argument("--archive-dir", default="data/archive")
    project.add_argument("--derived-dir", default="data/derived")
    project.add_argument("--vault", default="data/vault")
    project.add_argument("--projects", default="data/projects.json")
    project.add_argument(
        "--scaffold-ideas",
        action="store_true",
        help="also create missing human idea notes under <vault>/ideas",
    )
    project.set_defaults(handler=_project_obsidian)

    render_ui = subcommands.add_parser(
        "render-ui",
        help="render one self-contained offline HTML page of every captured source",
    )
    render_ui.add_argument("--archive-dir", default="data/archive")
    render_ui.add_argument("--derived-dir", default="data/derived")
    render_ui.add_argument("--vault", default="data/vault")
    render_ui.add_argument("--limit", type=int, help="cap the number of items in the page")
    render_ui.add_argument(
        "--open",
        action="store_true",
        help="open the generated page in the default browser",
    )
    render_ui.set_defaults(handler=_render_ui)

    serve = subcommands.add_parser(
        "serve",
        help="serve the archive browser locally and persist triage annotations",
    )
    serve.add_argument("--archive-dir", default="data/archive")
    serve.add_argument("--derived-dir", default="data/derived")
    serve.add_argument("--vault", default="data/vault")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--query-log", default="data/control/query-log.jsonl")
    serve.add_argument("--projects", default="data/projects.json")
    serve.add_argument("--max-text-kb", type=int, default=1024)
    serve.add_argument("--no-llm", action="store_true", help="retrieval only; never calls a model")
    serve.add_argument("--base-url")
    serve.add_argument("--api-key")
    serve.add_argument("--model")
    serve.add_argument(
        "--open",
        action="store_true",
        help="open the served page in the default browser",
    )
    serve.set_defaults(handler=_serve)

    note = subcommands.add_parser(
        "note",
        help="annotate one source on its idea note",
    )
    note.add_argument("source_id")
    note.add_argument("--archive-dir", default="data/archive")
    note.add_argument("--vault", default="data/vault")
    note.add_argument("--my-title", help="personal title for the source")
    note.add_argument("--why", help="why this source was saved")
    note.add_argument("--status", help="triage status, e.g. inbox/keep/drop/done")
    note.add_argument(
        "--clear",
        action="append",
        choices=["my-title", "why"],
        default=[],
        help="remove one annotation field; repeatable",
    )
    note.set_defaults(handler=_set_note)

    scaffold_ideas = subcommands.add_parser(
        "scaffold-ideas",
        help="create missing human idea notes under <vault>/ideas without overwriting",
    )
    scaffold_ideas.add_argument("--archive-dir", default="data/archive")
    scaffold_ideas.add_argument("--vault", default="data/vault")
    scaffold_ideas.set_defaults(handler=_scaffold_ideas)

    scaffold_projects = subcommands.add_parser(
        "scaffold-projects",
        help="create missing human project profile notes under <vault>/projects",
    )
    scaffold_projects.add_argument("--vault", default="data/vault")
    scaffold_projects.add_argument("--projects", default="data/projects.json")
    scaffold_projects.set_defaults(handler=_scaffold_projects)

    profile_draft = subcommands.add_parser(
        "profile-draft",
        help="draft human project profiles from each project's own repository (README + manifest)",
    )
    profile_draft.add_argument("--projects", default="data/projects.json")
    profile_draft.add_argument("--vault", default="data/vault")
    profile_draft.add_argument(
        "--repo",
        help="draft one project from an explicit repository path; requires --id",
    )
    profile_draft.add_argument("--id", help="project id to use with --repo")
    profile_draft.add_argument(
        "--limit",
        type=int,
        help="draft at most N projects that declare repo_path",
    )
    profile_draft.set_defaults(handler=_profile_draft)

    decision_new = subcommands.add_parser(
        "decision-new",
        help="create a human decision note under <vault>/decisions without overwriting",
    )
    decision_new.add_argument("--vault", default="data/vault")
    decision_new.add_argument("--title", required=True)
    decision_new.add_argument("--problem", default="")
    decision_new.add_argument("--option", action="append")
    decision_new.add_argument("--chosen", default="")
    decision_new.add_argument("--rationale", default="")
    decision_new.add_argument("--follow-up", action="append")
    decision_new.add_argument("--project", action="append")
    decision_new.add_argument("--tag", action="append")
    decision_new.add_argument("--date", help="ISO date; defaults to today in UTC")
    decision_new.set_defaults(handler=_decision_new)

    decision_search = subcommands.add_parser(
        "decision-search",
        help="search human decision notes by terms",
    )
    decision_search.add_argument("query")
    decision_search.add_argument("--vault", default="data/vault")
    decision_search.add_argument("--limit", type=int, default=20)
    decision_search.set_defaults(handler=_decision_search)

    outcome_new = subcommands.add_parser(
        "outcome-new",
        help="record a human outcome note under <vault>/outcomes without overwriting",
    )
    outcome_new.add_argument("--vault", default="data/vault")
    outcome_new.add_argument("--title", required=True)
    outcome_new.add_argument(
        "--kind",
        required=True,
        choices=[str(kind) for kind in OutcomeKind],
    )
    outcome_new.add_argument("--source-id", help="source this outcome refers to")
    outcome_new.add_argument(
        "--decision", help="decision note path or wikilink this outcome closes"
    )
    outcome_new.add_argument("--rating", type=int, help="personal rating 1-5")
    outcome_new.add_argument("--text", default="", help="free-form outcome notes")
    outcome_new.add_argument("--tag", action="append")
    outcome_new.add_argument("--date", help="ISO date; defaults to today in UTC")
    outcome_new.set_defaults(handler=_outcome_new)

    outcome_list = subcommands.add_parser(
        "outcome-list",
        help="list human outcome notes, optionally filtered by source or decision",
    )
    outcome_list.add_argument("--vault", default="data/vault")
    outcome_list.add_argument("--source-id", help="only outcomes for this source")
    outcome_list.add_argument("--decision", help="only outcomes for this decision note")
    outcome_list.add_argument("--limit", type=int, default=50)
    outcome_list.set_defaults(handler=_outcome_list)

    dedup = subcommands.add_parser(
        "dedup-candidates",
        help="detect duplicate candidate groups across latest captures; read-only, no merge",
    )
    dedup.add_argument("--archive-dir", default="data/archive")
    dedup.add_argument("--threshold", type=float, default=0.85)
    dedup.set_defaults(handler=_dedup_candidates)

    merge_record = subcommands.add_parser(
        "merge-record",
        help="record a human merge decision under <vault>/merges without overwriting",
    )
    merge_record.add_argument("--vault", default="data/vault")
    merge_record.add_argument("--canonical", required=True, help="canonical source id")
    merge_record.add_argument(
        "--merged",
        required=True,
        action="append",
        help="source id merged into the canonical one; repeatable",
    )
    merge_record.add_argument("--reason", required=True)
    merge_record.add_argument("--date", help="ISO date; defaults to today in UTC")
    merge_record.set_defaults(handler=_merge_record)

    merge_list = subcommands.add_parser(
        "merge-list",
        help="list human merge decisions and the canonical source map",
    )
    merge_list.add_argument("--vault", default="data/vault")
    merge_list.add_argument("--limit", type=int, default=50)
    merge_list.set_defaults(handler=_merge_list)

    quickstart = subcommands.add_parser(
        "quickstart",
        help="build a synthetic demo archive and vault projection in one step",
    )
    quickstart.add_argument("--demo-dir", default=str(DEFAULT_DEMO_DIR))
    quickstart.add_argument(
        "--manifest",
        help="capture manifest path; defaults to examples/manual-capture/manifest.json",
    )
    quickstart.set_defaults(handler=_quickstart)

    install = subcommands.add_parser(
        "install-schedule",
        help="install a Windows Task Scheduler entry running refresh on an interval",
    )
    install.add_argument("--interval", type=int, default=60, help="interval in minutes")
    install.add_argument("--task-name", default="SourcefolioRefresh")
    install.add_argument(
        "--refresh-arg",
        action="append",
        help="extra argument passed to the refresh command; repeatable",
    )
    install.add_argument(
        "--dry-run",
        action="store_true",
        help="print the scheduler command without executing it",
    )
    install.set_defaults(handler=_install_schedule)

    uninstall = subcommands.add_parser(
        "uninstall-schedule",
        help="remove the refresh Windows Task Scheduler entry",
    )
    uninstall.add_argument("--task-name", default="SourcefolioRefresh")
    uninstall.add_argument(
        "--dry-run",
        action="store_true",
        help="print the scheduler command without executing it",
    )
    uninstall.set_defaults(handler=_uninstall_schedule)

    context = subcommands.add_parser(
        "context",
        help="build a session context brief from projects, matches, and decisions",
    )
    context.add_argument("--vault", default="data/vault")
    context.add_argument("--derived-dir", default="data/derived")
    context.add_argument("--archive-dir", default="data/archive")
    context.add_argument("--projects", default="data/projects.json")
    context.add_argument(
        "--format",
        dest="context_format",
        choices=("json", "markdown"),
        default="json",
    )
    context.set_defaults(handler=_context)

    llm_catalog = subcommands.add_parser(
        "llm-catalog",
        help="build a deduplicated catalog of works from a collection's latest captures",
    )
    llm_catalog.add_argument("--collection", required=True)
    llm_catalog.add_argument("--archive-dir", default="data/archive")
    llm_catalog.add_argument("--derived-dir", default="data/derived")
    llm_catalog.add_argument("--vault", default="data/vault")
    llm_catalog.add_argument("--limit", type=int, help="process at most N captures")
    llm_catalog.add_argument("--refresh", action="store_true", help="ignore the cache and re-query")
    llm_catalog.add_argument("--dry-run", action="store_true", help="report without writing")
    llm_catalog.add_argument("--base-url")
    llm_catalog.add_argument("--api-key")
    llm_catalog.add_argument("--model")
    llm_catalog.set_defaults(handler=_llm_catalog)

    repo_catalog = subcommands.add_parser(
        "repo-catalog",
        help="build a live GitHub repository catalog for one collection",
    )
    repo_catalog.add_argument("--collection", required=True)
    repo_catalog.add_argument("--archive-dir", default="data/archive")
    repo_catalog.add_argument("--derived-dir", default="data/derived")
    repo_catalog.add_argument("--vault", default="data/vault")
    repo_catalog.add_argument("--limit", type=int, help="process at most N captures")
    repo_catalog.add_argument(
        "--refresh",
        action="store_true",
        help="ignore the cache and re-fetch repository metadata",
    )
    repo_catalog.add_argument("--dry-run", action="store_true", help="report without writing")
    repo_catalog.add_argument("--token", help="GitHub API token; defaults to env GITHUB_TOKEN")
    repo_catalog.set_defaults(handler=_repo_catalog)

    project_fit = subcommands.add_parser(
        "project-fit",
        help="match a collection's items to the user's projects and write per-project briefs",
    )
    project_fit.add_argument(
        "--collection",
        action="append",
        help="collection name; repeat to scan several; omit to scan every source",
    )
    project_fit.add_argument("--projects", default="data/projects.json")
    project_fit.add_argument(
        "--profiles",
        help="directory of per-project profile notes named <project.id>.md",
    )
    project_fit.add_argument("--archive-dir", default="data/archive")
    project_fit.add_argument("--derived-dir", default="data/derived")
    project_fit.add_argument("--vault", default="data/vault")
    project_fit.add_argument("--limit", type=int, help="process at most N captures")
    project_fit.add_argument("--concurrency", type=int, default=1)
    project_fit.add_argument("--batch-size", type=int, default=1)
    project_fit.add_argument("--max-tokens", type=int)
    project_fit.add_argument(
        "--max-ocr-kb",
        type=int,
        default=20,
        help="cap concatenated OCR text per item in KB",
    )
    project_fit.add_argument("--refresh", action="store_true", help="ignore the cache and re-query")
    project_fit.add_argument("--dry-run", action="store_true", help="report without writing")
    project_fit.add_argument("--base-url")
    project_fit.add_argument("--api-key")
    project_fit.add_argument("--model")
    project_fit.set_defaults(handler=_project_fit)

    aspect_fit = subcommands.add_parser(
        "aspect-fit",
        help="classify saved items into controlled thematic aspects",
    )
    aspect_fit.add_argument(
        "--collection",
        action="append",
        help="collection name; repeat to scan several; omit to scan every source",
    )
    aspect_fit.add_argument("--archive-dir", default="data/archive")
    aspect_fit.add_argument("--derived-dir", default="data/derived")
    aspect_fit.add_argument("--limit", type=int, help="process at most N captures")
    aspect_fit.add_argument("--concurrency", type=int, default=1)
    aspect_fit.add_argument("--batch-size", type=int, default=1)
    aspect_fit.add_argument("--max-tokens", type=int)
    aspect_fit.add_argument(
        "--max-ocr-kb",
        type=int,
        default=20,
        help="cap concatenated OCR text per item in KB",
    )
    aspect_fit.add_argument("--refresh", action="store_true", help="ignore the cache and re-query")
    aspect_fit.add_argument("--dry-run", action="store_true", help="report without writing")
    aspect_fit.add_argument("--base-url")
    aspect_fit.add_argument("--api-key")
    aspect_fit.add_argument("--model")
    aspect_fit.set_defaults(handler=_aspect_fit)

    registry_extract = subcommands.add_parser(
        "registry-extract",
        help="extract anchored candidate mentions from saved items for each project",
    )
    registry_extract.add_argument("--projects", default="data/projects.json")
    registry_extract.add_argument("--profiles", default="data/vault/projects")
    registry_extract.add_argument("--archive-dir", default="data/archive")
    registry_extract.add_argument("--derived-dir", default="data/derived")
    registry_extract.add_argument("--vault", default="data/vault")
    registry_extract.add_argument(
        "--project",
        action="append",
        help="project id to extract for; repeat to restrict the set",
    )
    registry_extract.add_argument(
        "--collection",
        action="append",
        help="collection name; repeat to scan several; omit to scan every source",
    )
    registry_extract.add_argument("--limit", type=int, help="process at most N captures")
    registry_extract.add_argument(
        "--max-ocr-kb",
        type=int,
        default=20,
        help="cap concatenated OCR text per item in KB",
    )
    registry_extract.add_argument(
        "--max-caption-kb",
        type=int,
        default=20,
        help="cap concatenated caption text per item in KB",
    )
    registry_extract.add_argument(
        "--refresh", action="store_true", help="ignore the cache and re-query"
    )
    registry_extract.add_argument(
        "--new",
        action="store_true",
        help="process only source/capture/project pairs that have no stored route yet",
    )
    registry_extract.add_argument(
        "--report",
        help="write an immutable JSON report; use a new path per run",
    )
    registry_extract.add_argument("--concurrency", type=int, default=1)
    registry_extract.add_argument("--batch-size", type=int, default=1)
    registry_extract.add_argument("--max-tokens", type=int)
    registry_extract.add_argument("--dry-run", action="store_true", help="report without writing")
    registry_extract.add_argument("--base-url")
    registry_extract.add_argument("--api-key")
    registry_extract.add_argument("--model")
    registry_extract.set_defaults(handler=_registry_extract)

    registry_build = subcommands.add_parser(
        "registry-build",
        help="aggregate extracted routes into a candidate snapshot",
    )
    registry_build.add_argument("--projects", default="data/projects.json")
    registry_build.add_argument("--archive-dir", default="data/archive")
    registry_build.add_argument("--derived-dir", default="data/derived")
    registry_build.add_argument("--vault", default="data/vault")
    registry_build.add_argument("--dry-run", action="store_true", help="report without writing")
    registry_build.add_argument(
        "--show-unrouted",
        action="store_true",
        help="include ids of captures without a route",
    )
    registry_build.set_defaults(handler=_registry_build)

    registry_queue = subcommands.add_parser(
        "registry-queue",
        help="render the candidate queue for projects and persist registry views",
    )
    registry_queue.add_argument("--projects", default="data/projects.json")
    registry_queue.add_argument("--archive-dir", default="data/archive")
    registry_queue.add_argument("--derived-dir", default="data/derived")
    registry_queue.add_argument("--vault", default="data/vault")
    registry_queue.add_argument(
        "--project",
        action="append",
        help="project id to include; repeat to restrict the set",
    )
    registry_queue.add_argument(
        "--status",
        choices=tuple(item.value for item in DecisionStatus),
    )
    registry_queue.add_argument("--limit", type=int, help="cap candidates per project")
    registry_queue.add_argument(
        "--min-fit",
        choices=tuple(item.value for item in FitLevel),
        help="hide candidates below this fit level",
    )
    registry_queue.add_argument(
        "--format",
        dest="format",
        choices=("json", "markdown"),
        default="json",
    )
    registry_queue.add_argument("--dry-run", action="store_true", help="report without writing")
    registry_queue.set_defaults(handler=_registry_queue)

    candidate_decide = subcommands.add_parser(
        "candidate-decide",
        help="record a human decision on one registry candidate",
    )
    candidate_decide.add_argument("--candidate-id", required=True)
    candidate_decide.add_argument(
        "--status",
        choices=tuple(item.value for item in DecisionStatus),
        default=DecisionStatus.INBOX.value,
    )
    candidate_decide.add_argument("--rationale")
    candidate_decide.add_argument("--approved-by")
    candidate_decide.add_argument("--merge-into")
    candidate_decide.add_argument("--outcome")
    candidate_decide.add_argument("--projects", default="data/projects.json")
    candidate_decide.add_argument("--derived-dir", default="data/derived")
    candidate_decide.add_argument("--vault", default="data/vault")
    candidate_decide.set_defaults(handler=_candidate_decide)

    refresh = subcommands.add_parser(
        "refresh",
        help="re-import a new capture and rebuild generated views, optionally matching projects",
    )
    refresh.add_argument("--capture", help="collection-capture/v1 JSON to import first")
    refresh.add_argument("--archive-dir", default="data/archive")
    refresh.add_argument("--control-db", default="data/control/capture.sqlite3")
    refresh.add_argument("--derived-dir", default="data/derived")
    refresh.add_argument("--vault", default="data/vault")
    refresh.add_argument("--projects", default="data/projects.json")
    refresh.add_argument("--profiles", help="directory of per-project profile notes")
    refresh.add_argument("--scaffold-ideas", action="store_true")
    refresh.add_argument("--concurrency", type=int, default=4)
    refresh.add_argument(
        "--fit", action="store_true", help="also run project-fit over --collection"
    )
    refresh.add_argument(
        "--registry",
        action="store_true",
        help="also run registry-extract before rebuilding views; needs model config",
    )
    refresh.add_argument(
        "--collection", action="append", help="collection for project-fit; repeatable"
    )
    refresh.add_argument("--limit", type=int, help="cap captures for project-fit")
    refresh.add_argument("--max-ocr-kb", type=int, default=20)
    refresh.add_argument("--refresh", action="store_true", help="ignore the project-fit cache")
    refresh.add_argument("--dry-run", action="store_true")
    refresh.add_argument("--base-url")
    refresh.add_argument("--api-key")
    refresh.add_argument("--model")
    refresh.set_defaults(handler=_refresh)

    evidence_pack = subcommands.add_parser(
        "evidence-pack",
        help="build a retrieval-only JSON or Markdown evidence pack",
    )
    evidence_pack.add_argument("query")
    evidence_pack.add_argument("--archive-dir", default="data/archive")
    evidence_pack.add_argument("--derived-dir", default="data/derived")
    evidence_pack.add_argument(
        "--format",
        dest="pack_format",
        choices=("json", "markdown"),
        default="json",
    )
    evidence_pack.add_argument("--limit", type=int, default=10)
    evidence_pack.add_argument("--excerpt-limit", type=int, default=3)
    evidence_pack.add_argument("--collection")
    evidence_pack.add_argument("--kind", choices=tuple(item.value for item in SourceKind))
    evidence_pack.add_argument("--status", choices=tuple(item.value for item in CaptureStatus))
    evidence_pack.add_argument("--max-text-kb", type=int, default=1024)
    evidence_pack.set_defaults(handler=_evidence_pack)

    ask = subcommands.add_parser(
        "ask",
        help="answer a question from retrieved evidence, optionally with a grounded LLM synthesis",
    )
    ask.add_argument("query")
    ask.add_argument(
        "--project",
        help="inject this project's context into the answer prompt and label the note",
    )
    ask.add_argument("--projects", default="data/projects.json")
    ask.add_argument("--no-llm", action="store_true", help="retrieval only; never calls a model")
    ask.add_argument("--format", dest="ask_format", choices=("json", "markdown"), default="json")
    ask.add_argument("--limit", type=int, default=10)
    ask.add_argument("--excerpt-limit", type=int, default=3)
    ask.add_argument("--archive-dir", default="data/archive")
    ask.add_argument("--derived-dir", default="data/derived")
    ask.add_argument("--vault", default="data/vault")
    ask.add_argument("--collection")
    ask.add_argument("--kind", choices=tuple(item.value for item in SourceKind))
    ask.add_argument("--status", choices=tuple(item.value for item in CaptureStatus))
    ask.add_argument("--max-text-kb", type=int, default=1024)
    ask.add_argument("--base-url")
    ask.add_argument("--api-key")
    ask.add_argument("--model")
    ask.set_defaults(handler=_ask)

    verify_pack = subcommands.add_parser(
        "evidence-pack-verify",
        help="verify a saved evidence pack against packets and derived records",
    )
    verify_pack.add_argument("pack", help="path to evidence-pack/v1 JSON")
    verify_pack.add_argument("--archive-dir", default="data/archive")
    verify_pack.add_argument("--derived-dir", default="data/derived")
    verify_pack.add_argument("--verify-bytes", action="store_true")
    verify_pack.add_argument("--output", help="write an immutable integrity report")
    verify_pack.set_defaults(handler=_evidence_pack_verify)

    search = subcommands.add_parser("search", help="search archived source metadata and text")
    search.add_argument("query")
    search.add_argument("--archive-dir", default="data/archive")
    search.add_argument("--derived-dir", default="data/derived")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--collection")
    search.add_argument("--kind", choices=tuple(item.value for item in SourceKind))
    search.add_argument("--status", choices=tuple(item.value for item in CaptureStatus))
    search.add_argument("--max-text-kb", type=int, default=1024)
    search.add_argument(
        "--project", help="filter results to sources classified for this project id"
    )
    search.add_argument(
        "--min-fit",
        choices=("high", "medium", "low"),
        default="low",
        help="minimum project fit when --project is used",
    )
    search.add_argument(
        "--aspect",
        choices=ASPECT_TAGS,
        help="filter results to sources classified with this thematic aspect",
    )
    search.add_argument(
        "--min-confidence",
        choices=("high", "medium", "low"),
        default="low",
        help="minimum aspect confidence when --aspect is used",
    )
    search.add_argument("--projects", default="data/projects.json")
    search.set_defaults(handler=_search)

    classify = subcommands.add_parser(
        "classify-coverage",
        help="report project classification coverage across latest captures; read-only",
    )
    classify.add_argument("--archive-dir", default="data/archive")
    classify.add_argument("--derived-dir", default="data/derived")
    classify.add_argument("--projects", default="data/projects.json")
    classify.set_defaults(handler=_classify_coverage)

    aspect_coverage = subcommands.add_parser(
        "aspect-coverage",
        help="report thematic aspect classification coverage across latest captures; read-only",
    )
    aspect_coverage.add_argument("--archive-dir", default="data/archive")
    aspect_coverage.add_argument("--derived-dir", default="data/derived")
    aspect_coverage.set_defaults(handler=_aspect_coverage)

    resource_enrich = subcommands.add_parser(
        "resource-enrich",
        help="enrich registry resource candidates with canonical urls and descriptions",
    )
    resource_enrich.add_argument("--derived-dir", default="data/derived")
    resource_enrich.add_argument("--limit", type=int, help="process at most N candidates")
    resource_enrich.add_argument("--concurrency", type=int, default=1)
    resource_enrich.add_argument("--batch-size", type=int, default=8)
    resource_enrich.add_argument("--max-tokens", type=int)
    resource_enrich.add_argument(
        "--refresh", action="store_true", help="ignore the cache and re-query"
    )
    resource_enrich.add_argument("--dry-run", action="store_true", help="report without writing")
    resource_enrich.add_argument("--base-url")
    resource_enrich.add_argument("--api-key")
    resource_enrich.add_argument("--model")
    resource_enrich.set_defaults(handler=_resource_enrich)

    resource_library = subcommands.add_parser(
        "resource-library",
        help="print the merged resource library as JSON; read-only",
    )
    resource_library.add_argument("--derived-dir", default="data/derived")
    resource_library.add_argument("--kind", help="keep only candidates of this kind")
    resource_library.set_defaults(handler=_resource_library)

    evaluate = subcommands.add_parser(
        "search-evaluate",
        help="evaluate judged queries with hit rate, MRR, recall, and precision",
    )
    evaluate.add_argument("queries", help="path to search-evaluation/v1 JSON")
    evaluate.add_argument("--archive-dir", default="data/archive")
    evaluate.add_argument("--derived-dir", default="data/derived")
    evaluate.add_argument("--max-text-kb", type=int, default=1024)
    evaluate.set_defaults(handler=_search_evaluate)

    schema = subcommands.add_parser("schema", help="export a versioned JSON Schema")
    schema.add_argument(
        "contract",
        choices=(
            "source-packet",
            "evidence-item",
            "capture-task",
            "search-evaluation",
            "extraction-record",
            "evidence-pack",
            "evidence-pack-integrity",
            "ocr-backlog-report",
            "ocr-evaluation",
            "ocr-evaluation-report",
            "collection-capture",
            "registry-route",
            "candidate-record",
            "registry-snapshot",
            "candidate-decision",
            "visual-note",
        ),
    )
    schema.set_defaults(handler=_export_schema)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (OSError, ValueError, ValidationError, ImmutableStoreConflict) as exc:
        parser.exit(2, f"error: {exc}\n")
    return 2
