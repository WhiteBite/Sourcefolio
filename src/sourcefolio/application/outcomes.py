from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import yaml

from sourcefolio.application.frontmatter import parse_frontmatter
from sourcefolio.application.projection_ports import HumanNoteReader, HumanNoteStore
from sourcefolio.application.slugs import slugify


class OutcomeKind(StrEnum):
    WATCHED = "watched"
    ABANDONED = "abandoned"
    USED = "used"
    REJECTED = "rejected"
    VALIDATED = "validated"


@dataclass(frozen=True)
class OutcomeDraft:
    title: str
    kind: OutcomeKind
    date: str
    source_id: str | None = None
    decision: str | None = None
    rating: int | None = None
    text: str = ""
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.title.strip():
            raise ValueError("outcome title must not be blank")
        if not self.date.strip():
            raise ValueError("outcome date must not be blank")
        if self.source_id is None and self.decision is None:
            raise ValueError("outcome requires a source_id or a decision link")
        if self.source_id is not None and not self.source_id.strip():
            raise ValueError("outcome source_id must not be blank")
        if self.decision is not None and not self.decision.strip():
            raise ValueError("outcome decision must not be blank")
        if self.rating is not None and not 1 <= self.rating <= 5:
            raise ValueError("outcome rating must be between 1 and 5")


@dataclass(frozen=True)
class OutcomeRecord:
    path: str
    title: str
    date: str
    kind: str
    rating: int | None
    source_id: str | None
    decision: str | None


def is_outcome_note(path: str, *, prefix: str) -> bool:
    if not path.endswith(".md"):
        return False
    if prefix:
        return path.startswith(f"{prefix}/")
    return "/" not in path


def _wikilink_target(path: str) -> str:
    return path[:-3] if path.endswith(".md") else path


def _as_rating(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def _as_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


class OutcomeScaffolder:
    def __init__(self, notes: HumanNoteStore) -> None:
        self._notes = notes

    @staticmethod
    def path_for(draft: OutcomeDraft) -> str:
        return f"{draft.date}-{draft.kind}-{slugify(draft.title)}.md"

    def scaffold(self, draft: OutcomeDraft) -> bool:
        return self._notes.create_if_absent(self.path_for(draft), self._render(draft))

    @staticmethod
    def _render(draft: OutcomeDraft) -> str:
        properties: dict[str, object] = {
            "date": draft.date,
            "title": draft.title,
            "type": "outcome",
            "outcome_kind": str(draft.kind),
            "provenance": "user_outcome",
        }
        if draft.rating is not None:
            properties["rating"] = draft.rating
        if draft.source_id is not None:
            properties["source_id"] = draft.source_id
        if draft.decision is not None:
            properties["decision"] = draft.decision
        if draft.tags:
            properties["tags"] = list(draft.tags)
        frontmatter = yaml.safe_dump(properties, allow_unicode=True, sort_keys=False).strip()
        lines = [
            "---",
            frontmatter,
            "---",
            "",
            f"# {draft.title}",
            "",
            f"Outcome: {draft.kind}",
            "",
        ]
        if draft.rating is not None:
            lines.extend([f"Rating: {draft.rating}/5", ""])
        if draft.decision is not None:
            target = _wikilink_target(draft.decision)
            lines.extend([f"Decision: [[{target}]]", ""])
        if draft.source_id is not None:
            lines.extend([f"Source: {draft.source_id}", ""])
        lines.extend(["## Notes", "", draft.text, ""])
        return "\n".join(lines)


class OutcomeLog:
    def __init__(self, notes: HumanNoteReader, note_prefix: str) -> None:
        self._notes = notes
        self._note_prefix = note_prefix

    def records(self) -> tuple[OutcomeRecord, ...]:
        found: list[OutcomeRecord] = []
        for path, content in self._notes.iter_notes():
            if not is_outcome_note(path, prefix=self._note_prefix):
                continue
            record = self._record(path, content)
            if record is not None:
                found.append(record)
        found.sort(key=lambda record: (record.date, record.path), reverse=True)
        return tuple(found)

    def for_source(self, source_id: str) -> tuple[OutcomeRecord, ...]:
        return tuple(record for record in self.records() if record.source_id == source_id)

    def for_decision(self, decision: str) -> tuple[OutcomeRecord, ...]:
        target = _wikilink_target(decision)
        return tuple(
            record
            for record in self.records()
            if record.decision is not None and _wikilink_target(record.decision) == target
        )

    @staticmethod
    def _record(path: str, content: str) -> OutcomeRecord | None:
        properties = parse_frontmatter(content).properties
        if str(properties.get("type", "")) != "outcome":
            return None
        title = _as_text(properties.get("title"))
        if title is None:
            return None
        date = properties.get("date", "")
        return OutcomeRecord(
            path=path,
            title=title,
            date=str(date),
            kind=str(properties.get("outcome_kind", "")),
            rating=_as_rating(properties.get("rating")),
            source_id=_as_text(properties.get("source_id")),
            decision=_as_text(properties.get("decision")),
        )
