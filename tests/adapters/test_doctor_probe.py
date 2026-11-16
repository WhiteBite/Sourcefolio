from __future__ import annotations

import shutil
import sys
from pathlib import Path

from conftest import write_fake_executable
from sourcefolio.adapters.doctor_probe import (
    FileSystemEnvironmentProbe,
    SubprocessToolProbe,
)

_TESSERACT_LANGS = """print("List of available languages in /tmp/tessdata/ (2):")
print("eng")
print("osd")
"""
_TESSERACT_ALL_LANGS = """print("List of available languages in /tmp/tessdata/ (3):")
print("eng")
print("osd")
print("rus")
"""


def isolate(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))


def fake(path: Path, body: str) -> Path:
    return write_fake_executable(
        path,
        f"""import sys

sys.stdout.reconfigure(encoding="utf-8")
{body}
""",
    )


def tesseract_fake(path: Path, languages_body: str) -> Path:
    return fake(
        path,
        f"""if "--version" in sys.argv:
    print("tesseract 5.4.0")
    raise SystemExit(0)
{languages_body}""",
    )


def test_interpreter_reports_version_and_path() -> None:
    check = SubprocessToolProbe().interpreter()

    assert check.name == "python"
    assert check.status == "ok"
    assert check.required is True
    assert sys.executable in check.detail


def test_tool_reports_version(monkeypatch, tmp_path: Path) -> None:
    executable = fake(tmp_path / "tool", 'print("tool-1.0")')
    isolate(monkeypatch, tmp_path)

    check = SubprocessToolProbe().tool(str(executable), extra="media")

    assert check.name == str(executable)
    assert check.status == "ok"
    assert "tool-1.0" in check.detail


def test_missing_tool_returns_hint(monkeypatch, tmp_path: Path) -> None:
    isolate(monkeypatch, tmp_path)

    check = SubprocessToolProbe().tool("yt-dlp", extra="media")

    assert check.status == "missing"
    assert check.detail == "not found"
    assert check.hint is not None
    assert "media" in check.hint


def test_failing_version_probe_degrades(monkeypatch, tmp_path: Path) -> None:
    executable = fake(tmp_path / "broken", "raise SystemExit(1)")
    isolate(monkeypatch, tmp_path)

    check = SubprocessToolProbe().tool(str(executable), extra="slides")

    assert check.status == "degraded"
    assert "--version failed" in check.detail


def test_tesseract_reports_missing_language_data(monkeypatch, tmp_path: Path) -> None:
    executable = tesseract_fake(tmp_path / "tesseract", _TESSERACT_LANGS)
    isolate(monkeypatch, tmp_path)

    check = SubprocessToolProbe().tool(
        str(executable),
        extra="native",
        languages=("eng", "rus"),
    )

    assert check.status == "degraded"
    assert "missing language data: rus" in check.detail
    assert check.hint is not None
    assert "--tessdata-dir" in check.hint


def test_tesseract_with_requested_language_is_ok(monkeypatch, tmp_path: Path) -> None:
    executable = tesseract_fake(tmp_path / "tesseract", _TESSERACT_LANGS)
    isolate(monkeypatch, tmp_path)

    check = SubprocessToolProbe().tool(
        str(executable),
        extra="native",
        languages=("eng",),
    )

    assert check.status == "ok"


def test_tesseract_with_all_languages_is_ok(monkeypatch, tmp_path: Path) -> None:
    executable = tesseract_fake(tmp_path / "tesseract", _TESSERACT_ALL_LANGS)
    isolate(monkeypatch, tmp_path)

    check = SubprocessToolProbe().tool(
        str(executable),
        extra="native",
        languages=("eng", "rus"),
    )

    assert check.status == "ok"


def test_failing_list_langs_degrades(monkeypatch, tmp_path: Path) -> None:
    executable = fake(
        tmp_path / "tesseract",
        """if "--version" in sys.argv:
    print("tesseract 5.4.0")
    raise SystemExit(0)
raise SystemExit(3)
""",
    )
    isolate(monkeypatch, tmp_path)

    check = SubprocessToolProbe().tool(
        str(executable),
        extra="native",
        languages=("eng",),
    )

    assert check.status == "degraded"
    assert "--list-langs failed" in check.detail


def test_module_probe_reports_installed_and_absent() -> None:
    probe = SubprocessToolProbe()

    installed = probe.module("json", extra="dev")
    absent = probe.module("definitely_absent_sourcefolio_module", extra="mcp")

    assert installed.status == "ok"
    assert absent.status == "missing"
    assert absent.hint is not None
    assert "mcp" in absent.hint


def test_environment_probe_checks_paths(tmp_path: Path) -> None:
    probe = FileSystemEnvironmentProbe()
    directory = tmp_path / "archive"
    directory.mkdir()
    file_path = tmp_path / "projects.json"
    file_path.write_text("{}", encoding="utf-8")

    assert probe.directory("archive", directory, required=True).status == "ok"
    assert probe.file("projects", file_path, required=False).status == "ok"
    missing = probe.directory("vault", tmp_path / "vault", required=False)
    assert missing.status == "missing"
    assert missing.required is False
    assert str(tmp_path / "vault") in missing.detail


def test_environment_probe_requires_all_env_variables(monkeypatch) -> None:
    probe = FileSystemEnvironmentProbe()
    monkeypatch.setenv("EV_LLM_BASE_URL", "http://localhost")
    monkeypatch.delenv("EV_LLM_API_KEY", raising=False)

    assert probe.env("EV_LLM_BASE_URL", "EV_LLM_API_KEY") is False

    monkeypatch.setenv("EV_LLM_API_KEY", "secret")

    assert probe.env("EV_LLM_BASE_URL", "EV_LLM_API_KEY") is True
