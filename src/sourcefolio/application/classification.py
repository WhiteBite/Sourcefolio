"""Unified read model for project classification of sources.

Classification is machine inference, not user fact: llm matches are
agent_inference produced by the project-fit runner, and collection
matches apply a human rule (the user files items into collections)
by machine. Neither signal is a creator claim nor a verified fact.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from sourcefolio.application.project_fit import FIT_RANK, Project, ProjectFitIndexEntry

_FITS = frozenset({"high", "medium", "low"})


@dataclass(frozen=True)
class ProjectMatch:
    project_id: str
    fit: str
    feature: str
    why: str
    signal: str


@dataclass(frozen=True)
class SourceClassification:
    source_id: str
    matches: tuple[ProjectMatch, ...]


@dataclass(frozen=True)
class ProjectCoverage:
    project_id: str
    high: int
    medium: int
    low: int


@dataclass(frozen=True)
class ClassificationCoverage:
    total_sources: int
    classified_sources: int
    unclassified_sources: int
    per_project: tuple[ProjectCoverage, ...]


def _normalize_collection(name: str) -> str:
    return " ".join(name.casefold().split())


class ClassificationReader:
    def __init__(
        self,
        entries: Mapping[str, ProjectFitIndexEntry],
        projects: tuple[Project, ...],
        *,
        source_collections: Mapping[str, tuple[str, ...]] | None = None,
        collection_fit: str = "medium",
    ) -> None:
        if collection_fit not in _FITS:
            raise ValueError("collection_fit must be high, medium or low")
        self._entries = entries
        self._projects = projects
        self._source_collections = source_collections or {}
        self._collection_fit = collection_fit
        self._known_ids = frozenset(project.id for project in projects)
        self._project_collections: dict[str, frozenset[str]] = {
            project.id: frozenset(_normalize_collection(name) for name in project.collections)
            for project in projects
        }

    def for_source(self, source_id: str) -> SourceClassification:
        entry = self._entries.get(source_id)
        collections = frozenset(
            _normalize_collection(name) for name in self._source_collections.get(source_id, ())
        )
        merged: dict[str, ProjectMatch] = {}
        if entry is not None:
            for match in entry.matches:
                if match.project_id not in self._known_ids:
                    continue
                merged[match.project_id] = ProjectMatch(
                    project_id=match.project_id,
                    fit=match.fit,
                    feature=match.feature,
                    why=match.why,
                    signal="llm",
                )
        if collections:
            for project in self._projects:
                if not collections & self._project_collections.get(project.id, frozenset()):
                    continue
                existing = merged.get(project.id)
                if existing is None:
                    merged[project.id] = ProjectMatch(
                        project_id=project.id,
                        fit=self._collection_fit,
                        feature="",
                        why="",
                        signal="collection",
                    )
                elif FIT_RANK[self._collection_fit] > FIT_RANK[existing.fit]:
                    merged[project.id] = ProjectMatch(
                        project_id=existing.project_id,
                        fit=self._collection_fit,
                        feature=existing.feature,
                        why=existing.why,
                        signal="llm+collection",
                    )
                else:
                    merged[project.id] = ProjectMatch(
                        project_id=existing.project_id,
                        fit=existing.fit,
                        feature=existing.feature,
                        why=existing.why,
                        signal="llm+collection",
                    )
        ordered = sorted(merged.values(), key=lambda item: (-FIT_RANK[item.fit], item.project_id))
        return SourceClassification(source_id=source_id, matches=tuple(ordered))

    def source_ids_for_project(self, project_id: str, *, min_fit: str = "low") -> frozenset[str]:
        if min_fit not in _FITS:
            raise ValueError("min_fit must be high, medium or low")
        if project_id not in self._known_ids:
            return frozenset()
        threshold = FIT_RANK[min_fit]
        candidates = set(self._entries) | set(self._source_collections)
        result: set[str] = set()
        for source_id in candidates:
            classification = self.for_source(source_id)
            if any(
                match.project_id == project_id and FIT_RANK[match.fit] >= threshold
                for match in classification.matches
            ):
                result.add(source_id)
        return frozenset(result)

    def coverage(self, source_ids: Iterable[str]) -> ClassificationCoverage:
        unique = sorted(set(source_ids))
        counts: dict[str, dict[str, int]] = {
            project.id: {"high": 0, "medium": 0, "low": 0} for project in self._projects
        }
        classified = 0
        for source_id in unique:
            classification = self.for_source(source_id)
            if classification.matches:
                classified += 1
            for match in classification.matches:
                counts[match.project_id][match.fit] += 1
        per_project = tuple(
            ProjectCoverage(
                project_id=project.id,
                high=counts[project.id]["high"],
                medium=counts[project.id]["medium"],
                low=counts[project.id]["low"],
            )
            for project in sorted(self._projects, key=lambda item: item.id)
        )
        return ClassificationCoverage(
            total_sources=len(unique),
            classified_sources=classified,
            unclassified_sources=len(unique) - classified,
            per_project=per_project,
        )
