from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from difflib import SequenceMatcher
from enum import StrEnum

import yaml

from sourcefolio.application.entity_extraction import find_repositories
from sourcefolio.application.frontmatter import parse_frontmatter
from sourcefolio.application.latest_captures import latest_capture_per_source
from sourcefolio.application.llm_catalog import normalize_title
from sourcefolio.application.ports import SourcePacketRepository
from sourcefolio.application.projection_ports import HumanNoteReader, HumanNoteStore
from sourcefolio.application.repo_catalog import parse_repo_ref
from sourcefolio.application.saved_index import saved_texts
from sourcefolio.application.slugs import slugify
from sourcefolio.domain.source import SourcePacket

_TOKEN = re.compile(r"\w+", re.UNICODE)
_MIN_TOKEN_LENGTH = 4
_MIN_TITLE_LENGTH = 8


class DedupReason(StrEnum):
    SAME_TITLE = "same_title"
    SIMILAR_TITLE = "similar_title"
    SHARED_REPOSITORY = "shared_repository"
    SHARED_WORK = "shared_work"


@dataclass(frozen=True)
class DedupCandidate:
    source_ids: tuple[str, ...]
    reason: DedupReason
    similarity: float
    detail: str

    def __post_init__(self) -> None:
        if len(self.source_ids) < 2:
            raise ValueError("dedup candidate requires at least two sources")
        if tuple(sorted(set(self.source_ids))) != self.source_ids:
            raise ValueError("dedup candidate sources must be sorted and unique")
        if not 0.0 <= self.similarity <= 1.0:
            raise ValueError("similarity must be within 0..1")


@dataclass(frozen=True)
class DedupReport:
    sources_scanned: int
    candidates: tuple[DedupCandidate, ...]


def _tokens(title: str) -> frozenset[str]:
    return frozenset(token for token in _TOKEN.findall(title) if len(token) >= _MIN_TOKEN_LENGTH)


def _comparable(left: str, right: str) -> bool:
    if left in right or right in left:
        return True
    return bool(_tokens(left) & _tokens(right))


def _packet_titles(packets: list[SourcePacket]) -> dict[str, str]:
    titles: dict[str, str] = {}
    for packet in packets:
        if packet.title is None:
            continue
        normalized = normalize_title(packet.title)
        if len(normalized) >= _MIN_TITLE_LENGTH:
            titles[packet.source_id] = normalized
    return titles


def _exact_title_groups(titles: Mapping[str, str]) -> list[DedupCandidate]:
    groups: dict[str, list[str]] = {}
    for source_id, title in titles.items():
        groups.setdefault(title, []).append(source_id)
    candidates: list[DedupCandidate] = []
    for title in sorted(groups):
        members = sorted(groups[title])
        if len(members) < 2:
            continue
        candidates.append(
            DedupCandidate(
                source_ids=tuple(members),
                reason=DedupReason.SAME_TITLE,
                similarity=1.0,
                detail=title,
            )
        )
    return candidates


def _similar_title_pairs(
    titles: Mapping[str, str],
    threshold: float,
) -> list[DedupCandidate]:
    ordered = sorted(titles)
    candidates: list[DedupCandidate] = []
    for index, left_id in enumerate(ordered):
        for right_id in ordered[index + 1 :]:
            left = titles[left_id]
            right = titles[right_id]
            if left == right or not _comparable(left, right):
                continue
            ratio = SequenceMatcher(None, left, right).ratio()
            if ratio < threshold:
                continue
            candidates.append(
                DedupCandidate(
                    source_ids=(left_id, right_id),
                    reason=DedupReason.SIMILAR_TITLE,
                    similarity=round(ratio, 4),
                    detail=f"{left} ~ {right}",
                )
            )
    return candidates


def _repository_groups(packets: list[SourcePacket]) -> list[DedupCandidate]:
    mentions: dict[str, list[str]] = {}
    for packet in packets:
        keys: set[str] = set()
        for text in saved_texts(packet):
            for url in find_repositories(text):
                ref = parse_repo_ref(url)
                if ref is not None:
                    keys.add(ref.key)
        for key in sorted(keys):
            mentions.setdefault(key, []).append(packet.source_id)
    candidates: list[DedupCandidate] = []
    for key in sorted(mentions):
        members = sorted(set(mentions[key]))
        if len(members) < 2:
            continue
        candidates.append(
            DedupCandidate(
                source_ids=tuple(members),
                reason=DedupReason.SHARED_REPOSITORY,
                similarity=1.0,
                detail=f"https://{key}",
            )
        )
    return candidates


def _work_groups(works: Mapping[str, str]) -> list[DedupCandidate]:
    groups: dict[str, list[str]] = {}
    for source_id, title in works.items():
        normalized = normalize_title(title)
        if normalized:
            groups.setdefault(normalized, []).append(source_id)
    candidates: list[DedupCandidate] = []
    for title in sorted(groups):
        members = sorted(set(groups[title]))
        if len(members) < 2:
            continue
        candidates.append(
            DedupCandidate(
                source_ids=tuple(members),
                reason=DedupReason.SHARED_WORK,
                similarity=1.0,
                detail=title,
            )
        )
    return candidates


class DedupDetector:
    def __init__(
        self,
        packets: SourcePacketRepository,
        *,
        similarity_threshold: float = 0.85,
        works: Mapping[str, str] | None = None,
    ) -> None:
        if not 0.0 < similarity_threshold <= 1.0:
            raise ValueError("similarity_threshold must be within (0, 1]")
        self._packets = packets
        self._threshold = similarity_threshold
        self._works = works or {}

    def detect(self) -> DedupReport:
        latest = latest_capture_per_source(self._packets.iter_packets())
        selected = [latest[source_id] for source_id in sorted(latest)]
        titles = _packet_titles(selected)
        candidates = [
            *_exact_title_groups(titles),
            *_similar_title_pairs(titles, self._threshold),
            *_repository_groups(selected),
            *_work_groups(self._works),
        ]
        candidates.sort(key=lambda item: (str(item.reason), item.source_ids, item.detail))
        return DedupReport(sources_scanned=len(selected), candidates=tuple(candidates))


@dataclass(frozen=True)
class MergeDraft:
    canonical: str
    merged: tuple[str, ...]
    reason: str
    date: str

    def __post_init__(self) -> None:
        if not self.canonical.strip():
            raise ValueError("merge canonical source must not be blank")
        if not self.merged:
            raise ValueError("merge requires at least one merged source")
        if any(not item.strip() for item in self.merged):
            raise ValueError("merged sources must not be blank")
        if self.canonical in self.merged:
            raise ValueError("canonical source cannot be merged into itself")
        if len(set(self.merged)) != len(self.merged):
            raise ValueError("merged sources must be unique")
        if not self.reason.strip():
            raise ValueError("merge reason must not be blank")
        if not self.date.strip():
            raise ValueError("merge date must not be blank")


@dataclass(frozen=True)
class MergeRecord:
    path: str
    date: str
    canonical: str
    merged: tuple[str, ...]
    reason: str


def is_merge_note(path: str, *, prefix: str) -> bool:
    if not path.endswith(".md"):
        return False
    if prefix:
        return path.startswith(f"{prefix}/")
    return "/" not in path


class MergeRecorder:
    def __init__(self, notes: HumanNoteStore) -> None:
        self._notes = notes

    @staticmethod
    def path_for(draft: MergeDraft) -> str:
        return f"{draft.date}-merge-{slugify(draft.canonical[-12:])}.md"

    def record(self, draft: MergeDraft) -> bool:
        return self._notes.create_if_absent(self.path_for(draft), self._render(draft))

    @staticmethod
    def _render(draft: MergeDraft) -> str:
        properties: dict[str, object] = {
            "date": draft.date,
            "type": "merge",
            "canonical": draft.canonical,
            "merged": list(draft.merged),
            "reason": draft.reason,
            "provenance": "user_outcome",
        }
        frontmatter = yaml.safe_dump(properties, allow_unicode=True, sort_keys=False).strip()
        lines = [
            "---",
            frontmatter,
            "---",
            "",
            f"# Merge into {draft.canonical}",
            "",
            "## Merged sources",
            "",
            *(f"- {item}" for item in draft.merged),
            "",
            "## Reason",
            "",
            draft.reason,
            "",
        ]
        return "\n".join(lines)


class MergeLog:
    def __init__(self, notes: HumanNoteReader, note_prefix: str) -> None:
        self._notes = notes
        self._note_prefix = note_prefix

    def records(self) -> tuple[MergeRecord, ...]:
        found: list[MergeRecord] = []
        for path, content in self._notes.iter_notes():
            if not is_merge_note(path, prefix=self._note_prefix):
                continue
            record = self._record(path, content)
            if record is not None:
                found.append(record)
        found.sort(key=lambda record: (record.date, record.path))
        return tuple(found)

    def canonical_map(self) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for record in self.records():
            for source_id in record.merged:
                mapping[source_id] = record.canonical
        return mapping

    def resolve(self, source_id: str) -> str:
        mapping = self.canonical_map()
        current = source_id
        seen = {source_id}
        while current in mapping:
            following = mapping[current]
            if following in seen:
                return current
            seen.add(following)
            current = following
        return current

    @staticmethod
    def _record(path: str, content: str) -> MergeRecord | None:
        properties = parse_frontmatter(content).properties
        if str(properties.get("type", "")) != "merge":
            return None
        canonical = properties.get("canonical")
        merged = properties.get("merged")
        if not isinstance(canonical, str) or not canonical.strip():
            return None
        if not isinstance(merged, list):
            return None
        members = tuple(str(item) for item in merged if str(item).strip())
        if not members:
            return None
        reason = properties.get("reason")
        return MergeRecord(
            path=path,
            date=str(properties.get("date", "")),
            canonical=canonical.strip(),
            merged=members,
            reason=str(reason) if isinstance(reason, str) else "",
        )
