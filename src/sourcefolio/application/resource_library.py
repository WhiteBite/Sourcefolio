"""Read model for the resource library.

Enrichment rows are agent_inference produced by the resource-enrichment runner:
they are rebuildable machine labels, not creator_claim, external observation or
user outcome, and urls must not be read as verified truth. Urls derived from
repo:github.com candidate keys are deterministic rewrites of the key, not
model output.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from sourcefolio.application.resource_enrichment import (
    RESOURCE_KINDS,
    ResourceEnrichmentIndexEntry,
)
from sourcefolio.domain.registry import Candidate

_REPO_KEY_PREFIX = "repo:github.com/"
_KIND_ORDER = {kind: position for position, kind in enumerate(RESOURCE_KINDS)}


@dataclass(frozen=True)
class ResourceRecord:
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


def derived_repo_url(key: str) -> str | None:
    if not key.startswith(_REPO_KEY_PREFIX):
        return None
    path = key[len(_REPO_KEY_PREFIX) :].strip("/")
    parts = [part for part in path.split("/") if part]
    if len(parts) < 2:
        return None
    return f"https://github.com/{parts[0]}/{parts[1]}"


class ResourceReader:
    def __init__(
        self,
        entries: Mapping[str, ResourceEnrichmentIndexEntry],
        candidates: Iterable[Candidate],
    ) -> None:
        self._entries = entries
        self._records = self._build(candidates)

    @property
    def has_enrichment(self) -> bool:
        return bool(self._entries)

    def all_resources(self) -> tuple[ResourceRecord, ...]:
        return self._records

    def for_kind(self, kind: str) -> tuple[ResourceRecord, ...]:
        return tuple(record for record in self._records if record.kind == kind)

    def search_filter(self, term: str) -> tuple[ResourceRecord, ...]:
        needle = term.strip().casefold()
        if not needle:
            return self._records
        return tuple(
            record
            for record in self._records
            if needle
            in " ".join(
                part for part in (record.name, record.key, record.one_liner, record.title) if part
            ).casefold()
        )

    def _build(self, candidates: Iterable[Candidate]) -> tuple[ResourceRecord, ...]:
        wanted = set(RESOURCE_KINDS)
        records: list[ResourceRecord] = []
        seen: set[tuple[str, str]] = set()
        for candidate in candidates:
            if candidate.kind.value not in wanted or candidate.stale:
                continue
            dedupe_key = (candidate.key, candidate.project_id)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            entry = self._entries.get(candidate.key)
            url: str | None = None
            url_source: str | None = None
            if entry is not None and entry.url is not None:
                url = entry.url
                url_source = "llm"
            else:
                derived = derived_repo_url(candidate.key)
                if derived is not None:
                    url = derived
                    url_source = "key"
            records.append(
                ResourceRecord(
                    key=candidate.key,
                    kind=candidate.kind.value,
                    name=entry.name if entry is not None else "",
                    url=url,
                    url_source=url_source,
                    one_liner=entry.one_liner if entry is not None else "",
                    confidence=entry.confidence if entry is not None else None,
                    mention_count=candidate.mention_count,
                    project_id=candidate.project_id,
                    title=candidate.title,
                    source_ids=tuple(candidate.source_ids),
                )
            )
        records.sort(
            key=lambda record: (
                -record.mention_count,
                _KIND_ORDER.get(record.kind, len(_KIND_ORDER)),
                record.key,
            )
        )
        return tuple(records)


def resource_record_view(record: ResourceRecord) -> dict[str, object]:
    return {
        "key": record.key,
        "kind": record.kind,
        "name": record.name,
        "url": record.url,
        "url_source": record.url_source,
        "one_liner": record.one_liner,
        "confidence": record.confidence,
        "mention_count": record.mention_count,
        "project_id": record.project_id,
        "title": record.title,
        "source_ids": list(record.source_ids),
    }
