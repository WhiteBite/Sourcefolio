from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import IO, Literal, Protocol
from urllib.parse import urlsplit

from pydantic import JsonValue

from sourcefolio.application.archive_capture import ArchiveCapture
from sourcefolio.application.commands import ArchiveCaptureCommand, ArtifactPayload
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.ports import SourcePacketRepository
from sourcefolio.application.saved_index import saved_index, saved_str
from sourcefolio.domain.common import ActorKind, Provenance
from sourcefolio.domain.source import (
    ArtifactRole,
    CaptureId,
    CaptureStatus,
    SourceId,
    SourcePacket,
)

_ACTOR_ID = "slides-image-fetcher"
_COLLECTOR = Provenance(
    actor_kind=ActorKind.TOOL,
    actor_id=_ACTOR_ID,
    method="urllib-image-download",
    version="1",
)
_IMAGE_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


class ImageFetcher(Protocol):
    def fetch(self, url: str) -> IO[bytes]:
        """Open a bounded byte stream for one image URL; the caller closes it."""
        ...


class ImageUrlResolver(Protocol):
    def resolve(self, url: str, limit: int) -> tuple[str, ...]:
        """Return fresh direct image URLs for one source page."""
        ...


@dataclass(frozen=True)
class FetchSlidesQuery:
    collection: str
    limit: int | None = None
    max_slides: int = 50

    def __post_init__(self) -> None:
        if not self.collection.strip():
            raise ValueError("collection name is required")
        if self.limit is not None and self.limit < 1:
            raise ValueError("limit must be at least 1")
        if self.max_slides < 1:
            raise ValueError("max_slides must be at least 1")


@dataclass(frozen=True)
class FetchSlidesItemResult:
    source_id: SourceId
    capture_id: CaptureId | None
    status: Literal["created", "skipped", "failed"]
    images_downloaded: int
    failed_indexes: tuple[int, ...]


@dataclass(frozen=True)
class FetchSlidesReport:
    collection: str
    sources: int
    images_downloaded: int
    failed: int
    created: int
    skipped: int
    results: tuple[FetchSlidesItemResult, ...]


def _suffix(url: str) -> str:
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    _, dot, extension = name.rpartition(".")
    return f".{extension.lower()}" if dot else ""


def _media_type(url: str) -> str:
    return _IMAGE_MEDIA_TYPES.get(_suffix(url), "image/jpeg")


def _filename(index: int, url: str) -> str:
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    return name if name else f"slide-{index:02}.jpg"


def _image_entries(packet: SourcePacket) -> tuple[tuple[int, str], ...]:
    images = saved_index(packet).get("images")
    if not isinstance(images, list):
        return ()
    return tuple(
        (index, item.strip())
        for index, item in enumerate(images, start=1)
        if isinstance(item, str) and item.strip()
    )


class FetchSlidesRunner:
    """Download slideshow images for a collection and archive them as image artifacts."""

    def __init__(
        self,
        *,
        packets: SourcePacketRepository,
        archive: ArchiveCapture,
        fetcher: ImageFetcher,
        resolver: ImageUrlResolver | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._packets = packets
        self._archive = archive
        self._fetcher = fetcher
        self._resolver = resolver
        self._clock = clock or (lambda: datetime.now(UTC))

    def run(self, query: FetchSlidesQuery) -> FetchSlidesReport:
        latest = latest_capture_per_source(self._packets.iter_packets())
        selected = self._select(query, latest)
        results: list[FetchSlidesItemResult] = []
        remaining = query.max_slides
        for packet in selected:
            if remaining <= 0:
                break
            result = self._process(packet, remaining)
            remaining -= result.images_downloaded
            results.append(result)
        return FetchSlidesReport(
            collection=query.collection,
            sources=len(selected),
            images_downloaded=sum(item.images_downloaded for item in results),
            failed=sum(len(item.failed_indexes) for item in results),
            created=sum(item.status == "created" for item in results),
            skipped=sum(item.status == "skipped" for item in results),
            results=tuple(results),
        )

    def _select(
        self,
        query: FetchSlidesQuery,
        latest: dict[SourceId, SourcePacket],
    ) -> list[SourcePacket]:
        collection = query.collection.casefold()
        selected = [
            packet
            for packet in latest.values()
            if collection in {item.name.casefold() for item in packet.collections}
            and saved_str(saved_index(packet), "type") == "slideshow"
            and (_image_entries(packet) or self._resolvable(packet))
        ]
        selected.sort(key=lambda packet: (-packet.captured_at.timestamp(), packet.capture_id))
        if query.limit is not None:
            selected = selected[: query.limit]
        return selected

    def _resolvable(self, packet: SourcePacket) -> bool:
        return self._resolver is not None and packet.source.canonical_url is not None

    def _resolve(self, packet: SourcePacket, limit: int) -> tuple[str, ...] | None:
        resolver = self._resolver
        canonical_url = packet.source.canonical_url
        if resolver is None or canonical_url is None:
            return None
        try:
            return resolver.resolve(canonical_url, limit)
        except Exception:
            return None

    def _download(
        self,
        entries: tuple[tuple[int, str], ...],
    ) -> tuple[list[tuple[int, str, IO[bytes]]], list[int]]:
        streams: list[tuple[int, str, IO[bytes]]] = []
        failed: list[int] = []
        for index, url in entries:
            try:
                streams.append((index, url, self._fetcher.fetch(url)))
            except Exception:
                failed.append(index)
        return streams, failed

    def _download_resolved(
        self,
        resolved: tuple[str, ...],
        remaining: int,
    ) -> tuple[list[tuple[int, str, IO[bytes]]], list[int], tuple[int, ...]]:
        entries = tuple(enumerate(resolved, start=1))
        allowed = entries[:remaining]
        budget_skipped = tuple(index for index, _ in entries[remaining:])
        streams, failed = self._download(allowed)
        return streams, failed, budget_skipped

    @staticmethod
    def _failed(packet: SourcePacket, failed: list[int]) -> FetchSlidesItemResult:
        return FetchSlidesItemResult(
            source_id=packet.source_id,
            capture_id=None,
            status="failed",
            images_downloaded=0,
            failed_indexes=tuple(failed),
        )

    def _process(self, packet: SourcePacket, remaining: int) -> FetchSlidesItemResult:
        saved = saved_index(packet)
        entries = _image_entries(packet)
        stored_count = len(entries)
        limitations: list[str] = []
        budget_skipped: tuple[int, ...] = ()
        failure_indexes: list[int] = []
        streams: list[tuple[int, str, IO[bytes]]] = []
        failed: list[int] = []
        resolved_used = False

        if entries:
            allowed = entries[:remaining]
            budget_skipped = tuple(index for index, _ in entries[remaining:])
            streams, failed = self._download(allowed)
            if not streams:
                failure_indexes = list(failed)
                resolved = self._resolve(packet, remaining)
                if resolved is None:
                    return self._failed(packet, failure_indexes)
                resolved_used = True
                if len(resolved) != stored_count:
                    limitations.append(f"resolved {len(resolved)} of {stored_count} stored images")
                streams, failed, budget_skipped = self._download_resolved(
                    resolved,
                    remaining,
                )
                failure_indexes = list(failed) or failure_indexes
        else:
            resolved = self._resolve(packet, remaining)
            if resolved is None:
                return self._failed(packet, [])
            resolved_used = True
            limitations.append("stored image metadata had no image URLs")
            streams, failed, budget_skipped = self._download_resolved(resolved, remaining)
            failure_indexes = list(failed)

        if not streams:
            return self._failed(packet, failure_indexes)

        if failed:
            limitations.append(f"failed to download image indexes: {', '.join(map(str, failed))}")
        if budget_skipped:
            limitations.append(
                "max-slides budget reached; skipped image indexes: "
                f"{', '.join(map(str, budget_skipped))}"
            )
        payloads = tuple(
            ArtifactPayload(
                role=ArtifactRole.ORIGINAL_IMAGE,
                media_type=_media_type(url),
                stream=stream,
                original_filename=_filename(index, url),
            )
            for index, url, stream in streams
        )
        metadata: dict[str, JsonValue] = {"saved_index": dict(saved)}
        if resolved_used:
            metadata["image_urls_source"] = "re-resolved"
        try:
            result = self._archive.handle(
                ArchiveCaptureCommand(
                    source=packet.source,
                    captured_at=packet.captured_at,
                    collector=_COLLECTOR,
                    artifacts=payloads,
                    status=CaptureStatus.COMPLETE if not limitations else CaptureStatus.PARTIAL,
                    title=saved_str(saved, "desc"),
                    collections=packet.collections,
                    limitations=tuple(limitations),
                    metadata=metadata,
                )
            )
        finally:
            for _, _, stream in streams:
                stream.close()
        return FetchSlidesItemResult(
            source_id=result.packet.source_id,
            capture_id=result.packet.capture_id,
            status="created" if result.created else "skipped",
            images_downloaded=len(streams),
            failed_indexes=tuple(failed),
        )
