from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from sourcefolio.adapters.executables import resolve_executable


def test_path_like_input_is_returned_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail(_name: str) -> str:
        raise AssertionError("path-like input must not touch the filesystem")

    monkeypatch.setattr(shutil, "which", fail)
    value = str(tmp_path / "nested" / "tool")
    assert resolve_executable(value) == value


def test_path_lookup_hit_is_returned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    expected = str(tmp_path / "tools" / "tool.exe")
    monkeypatch.setattr(shutil, "which", lambda name: expected if name == "tool" else None)
    assert resolve_executable("tool") == expected


def test_console_script_next_to_interpreter_is_found(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    sibling = tmp_path / "tool.exe"
    sibling.write_text("", encoding="utf-8")

    assert resolve_executable("tool") == str(sibling)
    assert resolve_executable("tool.exe") == str(sibling)


def test_path_lookup_wins_over_interpreter_sibling(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    (tmp_path / "tool.exe").write_text("", encoding="utf-8")
    expected = str(tmp_path / "path" / "tool.exe")
    monkeypatch.setattr(shutil, "which", lambda name: expected)

    assert resolve_executable("tool") == expected


def test_windows_native_install_directory_is_found(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "bin" / "python.exe"))
    install = tmp_path / "Tesseract-OCR" / "tesseract.exe"
    install.parent.mkdir()
    install.write_text("", encoding="utf-8")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "none"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    assert resolve_executable("tesseract") == str(install)


def test_unknown_name_is_returned_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))

    assert resolve_executable("definitely-not-installed") == "definitely-not-installed"
