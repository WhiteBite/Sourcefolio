from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from sourcefolio.adapters.filesystem import FileSystemHumanNoteStore
from sourcefolio.application.outcomes import (
    OutcomeDraft,
    OutcomeKind,
    OutcomeLog,
    OutcomeScaffolder,
)


def make_draft(
    *,
    title: str = "Смотреть властелин колец",
    kind: OutcomeKind = OutcomeKind.WATCHED,
    date: str = "2026-11-08",
    source_id: str | None = "src_" + "a" * 64,
    decision: str | None = None,
    rating: int | None = 4,
    text: str = "Понравилось.",
    tags: tuple[str, ...] = ("кино",),
) -> OutcomeDraft:
    return OutcomeDraft(
        title=title,
        kind=kind,
        date=date,
        source_id=source_id,
        decision=decision,
        rating=rating,
        text=text,
        tags=tags,
    )


def test_scaffold_creates_then_preserves(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    scaffolder = OutcomeScaffolder(notes=FileSystemHumanNoteStore(vault / "outcomes"))
    draft = make_draft()

    assert scaffolder.scaffold(draft) is True
    path = vault / "outcomes" / "2026-11-08-watched-smotret-vlastelin-kolets.md"
    assert path.is_file()

    content = path.read_text(encoding="utf-8")
    properties = yaml.safe_load(content.split("---", 2)[1])
    assert properties["type"] == "outcome"
    assert properties["outcome_kind"] == "watched"
    assert properties["provenance"] == "user_outcome"
    assert properties["rating"] == 4
    assert properties["source_id"] == "src_" + "a" * 64
    assert properties["tags"] == ["кино"]
    assert "agent_inference" not in content

    path.write_text("human edit", encoding="utf-8")
    assert scaffolder.scaffold(draft) is False
    assert path.read_bytes() == b"human edit"


def test_scaffold_with_decision_link(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    scaffolder = OutcomeScaffolder(notes=FileSystemHumanNoteStore(vault / "outcomes"))
    draft = make_draft(
        source_id=None,
        decision="decisions/2026-11-01-watch-more-films.md",
        kind=OutcomeKind.VALIDATED,
    )

    assert scaffolder.scaffold(draft) is True
    path = vault / "outcomes" / "2026-11-08-validated-smotret-vlastelin-kolets.md"
    content = path.read_text(encoding="utf-8")
    properties = yaml.safe_load(content.split("---", 2)[1])
    assert properties["decision"] == "decisions/2026-11-01-watch-more-films.md"
    assert "source_id" not in properties
    assert "[[decisions/2026-11-01-watch-more-films]]" in content


def test_scaffold_without_rating_omits_key(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    scaffolder = OutcomeScaffolder(notes=FileSystemHumanNoteStore(vault / "outcomes"))
    draft = make_draft(rating=None)

    assert scaffolder.scaffold(draft) is True
    path = vault / "outcomes" / "2026-11-08-watched-smotret-vlastelin-kolets.md"
    properties = yaml.safe_load(path.read_text(encoding="utf-8").split("---", 2)[1])
    assert "rating" not in properties


def test_log_lists_records_sorted_and_filters(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    outcomes = FileSystemHumanNoteStore(vault / "outcomes")
    scaffolder = OutcomeScaffolder(notes=outcomes)
    first_source = "src_" + "a" * 64
    second_source = "src_" + "b" * 64
    scaffolder.scaffold(make_draft(title="First film", date="2026-11-08", source_id=first_source))
    scaffolder.scaffold(
        make_draft(
            title="Second film",
            date="2026-11-09",
            source_id=second_source,
            kind=OutcomeKind.ABANDONED,
            rating=None,
        )
    )
    scaffolder.scaffold(
        make_draft(
            title="Decision outcome",
            date="2026-11-10",
            source_id=None,
            decision="decisions/2026-11-01-x.md",
            kind=OutcomeKind.USED,
        )
    )

    log = OutcomeLog(notes=FileSystemHumanNoteStore(vault), note_prefix="outcomes")
    records = log.records()

    assert len(records) == 3
    assert [record.date for record in records] == ["2026-11-10", "2026-11-09", "2026-11-08"]
    assert records[0].decision == "decisions/2026-11-01-x.md"
    assert records[0].source_id is None
    assert records[1].kind == "abandoned"
    assert records[1].rating is None

    assert len(log.for_source(first_source)) == 1
    assert log.for_source("src_" + "f" * 64) == ()
    assert len(log.for_decision("decisions/2026-11-01-x.md")) == 1
    assert len(log.for_decision("decisions/2026-11-01-x")) == 1
    assert log.for_decision("decisions/other.md") == ()


def test_log_ignores_non_outcome_notes(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    decisions = vault / "decisions"
    decisions.mkdir(parents=True)
    (decisions / "2026-11-08-real.md").write_text(
        "---\ndate: 2026-11-08\ntitle: Real\ntype: decision\n---\n",
        encoding="utf-8",
    )
    outcomes_dir = vault / "outcomes"
    outcomes_dir.mkdir(parents=True)
    (outcomes_dir / "stray.md").write_text(
        "---\ndate: 2026-11-08\ntitle: Stray\n---\n",
        encoding="utf-8",
    )

    log = OutcomeLog(notes=FileSystemHumanNoteStore(vault), note_prefix="outcomes")
    assert log.records() == ()


def test_draft_validation() -> None:
    with pytest.raises(ValueError):
        make_draft(title="")
    with pytest.raises(ValueError):
        make_draft(source_id=None, decision=None)
    with pytest.raises(ValueError):
        make_draft(rating=0)
    with pytest.raises(ValueError):
        make_draft(rating=6)
    with pytest.raises(ValueError):
        make_draft(source_id="  ", decision=None)
