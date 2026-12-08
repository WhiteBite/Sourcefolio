"""Read model for thematic aspect classification.

Aspect hits are agent_inference produced by the aspect-fit runner: they are
rebuildable machine labels, not creator_claim, external observation or user
outcome, and they must not be read as statements of truth.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from sourcefolio.application.aspect_fit import ASPECT_TAGS, CONFIDENCE_RANK, AspectFitIndexEntry

_CONFIDENCES = frozenset({"high", "medium", "low"})


@dataclass(frozen=True)
class AspectHit:
    tag: str
    confidence: str


@dataclass(frozen=True)
class SourceAspects:
    source_id: str
    hits: tuple[AspectHit, ...]


@dataclass(frozen=True)
class AspectTagCoverage:
    tag: str
    total: int
    high: int
    medium: int
    low: int


@dataclass(frozen=True)
class AspectCoverage:
    total_sources: int
    tagged_sources: int
    untagged_sources: int
    per_tag: tuple[AspectTagCoverage, ...]


class AspectReader:
    def __init__(self, entries: Mapping[str, AspectFitIndexEntry]) -> None:
        self._entries = entries

    def for_source(self, source_id: str) -> SourceAspects:
        entry = self._entries.get(source_id)
        if entry is None:
            return SourceAspects(source_id=source_id, hits=())
        best: dict[str, str] = {}
        for aspect in entry.aspects:
            if aspect.tag not in ASPECT_TAGS or aspect.confidence not in _CONFIDENCES:
                continue
            previous = best.get(aspect.tag)
            if previous is None or CONFIDENCE_RANK[aspect.confidence] > CONFIDENCE_RANK[previous]:
                best[aspect.tag] = aspect.confidence
        ordered = sorted(
            (AspectHit(tag=tag, confidence=confidence) for tag, confidence in best.items()),
            key=lambda hit: (-CONFIDENCE_RANK[hit.confidence], hit.tag),
        )
        return SourceAspects(source_id=source_id, hits=tuple(ordered))

    def source_ids_for_aspect(self, tag: str, *, min_confidence: str = "low") -> frozenset[str]:
        self._validate(tag=tag, min_confidence=min_confidence)
        threshold = CONFIDENCE_RANK[min_confidence]
        return frozenset(
            source_id
            for source_id in self._entries
            if any(
                hit.tag == tag and CONFIDENCE_RANK[hit.confidence] >= threshold
                for hit in self.for_source(source_id).hits
            )
        )

    def coverage(self, source_ids: Iterable[str]) -> AspectCoverage:
        unique = sorted(set(source_ids))
        counts: dict[str, dict[str, int]] = {
            tag: {"total": 0, "high": 0, "medium": 0, "low": 0} for tag in ASPECT_TAGS
        }
        tagged = 0
        for source_id in unique:
            hits = self.for_source(source_id).hits
            if hits:
                tagged += 1
            for hit in hits:
                counts[hit.tag]["total"] += 1
                counts[hit.tag][hit.confidence] += 1
        return AspectCoverage(
            total_sources=len(unique),
            tagged_sources=tagged,
            untagged_sources=len(unique) - tagged,
            per_tag=tuple(
                AspectTagCoverage(
                    tag=tag,
                    total=counts[tag]["total"],
                    high=counts[tag]["high"],
                    medium=counts[tag]["medium"],
                    low=counts[tag]["low"],
                )
                for tag in ASPECT_TAGS
            ),
        )

    @staticmethod
    def _validate(*, tag: str, min_confidence: str) -> None:
        if tag not in ASPECT_TAGS:
            raise ValueError(f"unknown aspect tag: {tag}")
        if min_confidence not in _CONFIDENCES:
            raise ValueError("min_confidence must be high, medium or low")
