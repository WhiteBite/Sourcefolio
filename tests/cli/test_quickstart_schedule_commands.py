from __future__ import annotations

import json
import sys
from pathlib import Path

from sourcefolio.cli import main


def test_quickstart_builds_demo_archive(tmp_path: Path, capsys) -> None:
    demo = tmp_path / "demo"

    assert main(["quickstart", "--demo-dir", str(demo)]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["schema_version"] == "quickstart-result/v1"
    assert first["capture_created"] is True
    assert first["source_card_documents"] >= 1
    assert first["next_steps"]
    assert (demo / "archive").is_dir()
    assert (demo / "vault" / "_generated" / "sourcefolio").is_dir()

    assert main(["quickstart", "--demo-dir", str(demo)]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["capture_created"] is False
    assert second["source_id"] == first["source_id"]
    assert second["capture_id"] == first["capture_id"]


def test_install_schedule_dry_run(tmp_path: Path, capsys) -> None:
    rc = main(["install-schedule", "--interval", "30", "--dry-run"])
    assert rc == 0
    output = json.loads(capsys.readouterr().out)
    assert output["schema_version"] == "schedule-result/v1"
    assert output["action"] == "install"
    assert output["dry_run"] is True
    assert output["installed"] is False
    if sys.platform == "win32":
        assert "schtasks" in output["scheduler_command_line"]
        assert "refresh" in output["refresh_command_line"]


def test_uninstall_schedule_dry_run(capsys) -> None:
    rc = main(["uninstall-schedule", "--dry-run"])
    assert rc == 0
    output = json.loads(capsys.readouterr().out)
    assert output["action"] == "uninstall"
    assert output["dry_run"] is True
