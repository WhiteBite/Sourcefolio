from __future__ import annotations

import json
from pathlib import Path

from sourcefolio.cli import main


def test_outcome_new_and_list(tmp_path: Path, capsys) -> None:
    vault = tmp_path / "vault"
    arguments = [
        "outcome-new",
        "--vault",
        str(vault),
        "--title",
        "Watched heat",
        "--kind",
        "watched",
        "--source-id",
        "src_abc",
        "--rating",
        "4",
        "--text",
        "solid pick",
        "--tag",
        "movies",
        "--date",
        "2026-12-07",
    ]

    assert main(arguments) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["created"] is True
    assert first["path"] == "2026-12-07-watched-watched-heat.md"
    assert first["outcomes_root"] == str((vault / "outcomes").resolve())

    note = vault / "outcomes" / "2026-12-07-watched-watched-heat.md"
    assert note.is_file()
    content = note.read_text(encoding="utf-8")
    assert "user_outcome" in content
    assert "watched" in content

    assert main(arguments) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["created"] is False

    assert main(["outcome-list", "--vault", str(vault)]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["count"] == 1
    assert listing["outcomes"][0]["kind"] == "watched"
    assert listing["outcomes"][0]["rating"] == 4
    assert listing["outcomes"][0]["source_id"] == "src_abc"

    assert main(["outcome-list", "--vault", str(vault), "--source-id", "src_other"]) == 0
    filtered = json.loads(capsys.readouterr().out)
    assert filtered["count"] == 0


def test_outcome_new_requires_source_or_decision(tmp_path: Path, capsys) -> None:
    vault = tmp_path / "vault"
    rc = main(
        [
            "outcome-new",
            "--vault",
            str(vault),
            "--title",
            "orphan",
            "--kind",
            "used",
        ]
    )
    assert rc == 2
    output = json.loads(capsys.readouterr().out)
    assert "source_id or a decision" in output["error"]
    assert not (vault / "outcomes").exists() or not list((vault / "outcomes").iterdir())
