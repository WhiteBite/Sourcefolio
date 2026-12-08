from __future__ import annotations

import json
from pathlib import Path

import pytest

from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemSourcePacketRepository,
)
from sourcefolio.adapters.filesystem.projections import FileSystemProjectionStore
from sourcefolio.application.quickstart import (
    QuickstartResult,
    load_demo_manifest,
    run_quickstart,
    shell_command,
)

REPO_EXAMPLE_MANIFEST = (
    Path(__file__).resolve().parents[2] / "examples" / "manual-capture" / "manifest.json"
)


def write_demo_fixture(root: Path) -> Path:
    manifest_dir = root / "manifest"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "caption.txt").write_text("синтетическая подпись", encoding="utf-8")
    manifest = {
        "schema_version": "capture-manifest/v1",
        "source": {
            "platform": "example",
            "kind": "video",
            "external_id": "demo-video-test",
            "canonical_url": "https://example.invalid/saved/demo-video-test",
        },
        "captured_at": "2026-11-03T12:00:00Z",
        "collector": {
            "actor_kind": "tool",
            "actor_id": "pytest",
            "method": "local-file-import",
            "version": "1",
        },
        "status": "complete",
        "title": "Synthetic saved video",
        "artifacts": [
            {
                "path": "caption.txt",
                "role": "caption_text",
                "media_type": "text/plain; charset=utf-8",
                "original_filename": "caption.txt",
            }
        ],
        "metadata": {"synthetic": True},
    }
    manifest_path = manifest_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest_path


def run_demo(demo_dir: Path, manifest_path: Path) -> QuickstartResult:
    archive_dir = demo_dir.resolve() / "archive"
    vault_dir = demo_dir.resolve() / "vault"
    artifacts = FileSystemArtifactStore(archive_dir)
    return run_quickstart(
        demo_dir=demo_dir,
        artifacts=artifacts,
        artifacts_locator=artifacts,
        packets=FileSystemSourcePacketRepository(archive_dir),
        store=FileSystemProjectionStore(vault_dir / "_generated" / "sourcefolio"),
        manifest_path=manifest_path,
    )


def test_quickstart_creates_capture_and_projection(tmp_path: Path) -> None:
    manifest_path = write_demo_fixture(tmp_path)
    demo_dir = tmp_path / "demo"

    result = run_demo(demo_dir, manifest_path)

    assert result.capture_created is True
    assert result.schema_version == "quickstart-result/v1"
    assert result.source_card_documents == 1
    assert result.overview_documents >= 1
    vault_generated = demo_dir.resolve() / "vault" / "_generated" / "sourcefolio" / "source-cards"
    cards = list(vault_generated.glob("*.md"))
    assert cards, "source cards must be written into the demo vault"
    assert len(result.next_steps) >= 2
    for step in result.next_steps:
        assert str(demo_dir.resolve() / "archive") in step.command


def test_quickstart_is_idempotent(tmp_path: Path) -> None:
    manifest_path = write_demo_fixture(tmp_path)
    demo_dir = tmp_path / "demo"

    first = run_demo(demo_dir, manifest_path)
    second = run_demo(demo_dir, manifest_path)

    assert first.capture_id == second.capture_id
    assert first.source_id == second.source_id
    assert second.capture_created is False
    assert second.source_card_documents == first.source_card_documents


def test_quickstart_missing_manifest_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="demo manifest not found"):
        load_demo_manifest(tmp_path / "absent.json")


def test_repo_example_manifest_parses() -> None:
    manifest = load_demo_manifest(REPO_EXAMPLE_MANIFEST)
    assert manifest.source.external_id == "demo-video-0001"
    assert len(manifest.artifacts) == 1


def test_shell_command_quotes_whitespace() -> None:
    assert shell_command(("sourcefolio", "search", "two words")) == 'sourcefolio search "two words"'
    assert shell_command(("plain", "args")) == "plain args"
