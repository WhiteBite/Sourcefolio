from __future__ import annotations

import json
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

from sourcefolio.adapters.filesystem import (
    FileSystemArtifactStore,
    FileSystemAspectFitIndex,
    FileSystemSourcePacketRepository,
)
from sourcefolio.adapters.filesystem.llm_cache import FileSystemLlmCache
from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.aspect_fit import (
    AspectFitQuery,
    AspectFitResult,
    AspectFitRunner,
    _build_user_prompt,
    _cache_key,
)
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.domain.common import ActorKind, Provenance
from sourcefolio.domain.source import (
    ArtifactRole,
    CollectionMembership,
    SourceIdentity,
    SourceKind,
    SourcePacket,
)

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)

UI_EFFECTS = {
    "aspects": [{"tag": "ui-effects", "confidence": "high"}],
    "summary": "motion design",
}

SOCIAL_FEATURE = {
    "aspects": [{"tag": "social-feature", "confidence": "medium"}],
    "summary": "matching flow",
}


class FakeChatClient:
    def __init__(self, responses: dict[str, dict[str, object]] | None = None) -> None:
        self.calls = 0
        self.prompts: list[str] = []
        self._responses = responses or {}

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        self.prompts.append(user_prompt)
        for marker, payload in self._responses.items():
            if marker in user_prompt:
                return "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
        return json.dumps({"aspects": [], "summary": ""})


def add_packet(root: Path, external_id: str, *, desc: str = "текст") -> SourcePacket:
    return (
        ArchiveCapture(
            artifacts=FileSystemArtifactStore(root),
            packets=FileSystemSourcePacketRepository(root),
        )
        .handle(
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
                metadata={"saved_index": {"desc": desc, "author": "author"}},
            )
        )
        .packet
    )


def runner(root: Path, client: FakeChatClient) -> AspectFitRunner:
    return AspectFitRunner(
        packets=FileSystemSourcePacketRepository(root),
        client=client,
        cache=FileSystemLlmCache(root / "derived", namespace=AspectFitRunner.CACHE_NAMESPACE),
        index=FileSystemAspectFitIndex(root / "derived"),
        model="test-model",
        clock=lambda: NOW,
        sleep=lambda _: None,
    )


def test_aspect_result_drops_unknown_tags_and_keeps_at_most_three() -> None:
    result = AspectFitResult.from_payload(
        {
            "aspects": [
                {"tag": "ui-effects", "confidence": "HIGH"},
                {"tag": "unknown-tag", "confidence": "high"},
                {"tag": "llm-feature", "confidence": "medium"},
                {"tag": "dev-tool", "confidence": "low"},
                {"tag": "meme", "confidence": "low"},
            ],
            "summary": "summary",
        }
    )

    assert [(item.tag, item.confidence) for item in result.aspects] == [
        ("ui-effects", "high"),
        ("llm-feature", "medium"),
        ("dev-tool", "low"),
    ]


def test_aspect_fit_processes_and_accumulates_index(tmp_path: Path) -> None:
    first = add_packet(tmp_path, "one", desc="interface transition")
    second = add_packet(tmp_path, "two", desc="matching chat")
    client = FakeChatClient({"interface transition": UI_EFFECTS, "matching chat": SOCIAL_FEATURE})

    runner(tmp_path, client).run(AspectFitQuery(collections=("Нейронки",), limit=1))
    report = runner(tmp_path, client).run(AspectFitQuery(collections=("Нейронки",)))

    assert report.items_scanned == 2
    assert report.per_aspect["ui-effects"] == 1
    assert report.per_aspect["social-feature"] == 1
    index = json.loads((tmp_path / "derived" / "aspect-fit" / "index.json").read_text("utf-8"))
    assert index["version"] == 1
    assert set(index["items"]) == {first.source_id, second.source_id}


def test_aspect_fit_skips_cached_on_rerun(tmp_path: Path) -> None:
    add_packet(tmp_path, "one", desc="interface transition")
    runner(tmp_path, FakeChatClient({"interface transition": UI_EFFECTS})).run(AspectFitQuery())

    second = FakeChatClient({"interface transition": UI_EFFECTS})
    report = runner(tmp_path, second).run(AspectFitQuery())

    assert (report.processed, report.skipped_cached, report.failed) == (0, 1, 0)
    assert second.calls == 0


def test_aspect_fit_refresh_requeries(tmp_path: Path) -> None:
    add_packet(tmp_path, "one", desc="interface transition")
    runner(tmp_path, FakeChatClient({"interface transition": UI_EFFECTS})).run(AspectFitQuery())

    client = FakeChatClient({"interface transition": UI_EFFECTS})
    report = runner(tmp_path, client).run(AspectFitQuery(refresh=True))

    assert (report.processed, report.skipped_cached, report.failed) == (1, 0, 0)
    assert client.calls == 1


def test_cache_key_is_stable_and_model_aware(tmp_path: Path) -> None:
    packet = add_packet(tmp_path, "one", desc="interface transition")
    prompt = _build_user_prompt(packet, "")

    assert _cache_key(packet, prompt, model="m") == _cache_key(packet, prompt, model="m")
    assert _cache_key(packet, prompt, model="m") != _cache_key(packet, prompt, model="n")


def test_aspect_fit_dry_run_writes_nothing(tmp_path: Path) -> None:
    add_packet(tmp_path, "one", desc="interface transition")
    client = FakeChatClient({"interface transition": UI_EFFECTS})

    report = runner(tmp_path, client).run(AspectFitQuery(dry_run=True))

    assert report.dry_run is True
    assert client.calls == 0
    assert len(report.previews) == 1
    assert not (tmp_path / "derived" / "aspect-fit").exists()


def test_aspect_fit_batches_several_items_in_one_call(tmp_path: Path) -> None:
    first = add_packet(tmp_path, "one", desc="interface transition")
    second = add_packet(tmp_path, "two", desc="matching chat")

    class BatchClient(FakeChatClient):
        def complete(self, system_prompt: str, user_prompt: str) -> str:
            self.calls += 1
            return json.dumps(
                [
                    dict(UI_EFFECTS, id=first.source_id),
                    dict(SOCIAL_FEATURE, id=second.source_id),
                ]
            )

    client = BatchClient()
    report = runner(tmp_path, client).run(AspectFitQuery(batch_size=2))

    assert client.calls == 1
    assert report.processed == 2
    assert report.failed == 0
    assert report.per_aspect["ui-effects"] == 1
    assert report.per_aspect["social-feature"] == 1


def test_aspect_fit_batch_falls_back_when_object_is_missing(tmp_path: Path) -> None:
    first = add_packet(tmp_path, "one", desc="interface transition")
    add_packet(tmp_path, "two", desc="matching chat")

    class BatchClient(FakeChatClient):
        def complete(self, system_prompt: str, user_prompt: str) -> str:
            self.calls += 1
            if self.calls == 1:
                return json.dumps([dict(UI_EFFECTS, id=first.source_id)])
            return json.dumps(SOCIAL_FEATURE)

    client = BatchClient()
    report = runner(tmp_path, client).run(AspectFitQuery(batch_size=2))

    assert client.calls == 2
    assert report.processed == 2
    assert report.failed == 0
