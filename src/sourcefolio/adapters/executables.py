from __future__ import annotations

import ntpath
import os
import shutil
import sys
from pathlib import Path

_WINDOWS_SUFFIXES = (".exe", ".cmd", ".bat")
_WINDOWS_NATIVE_INSTALLS: dict[str, tuple[tuple[str, ...], ...]] = {
    "tesseract": (
        ("%ProgramFiles%", "Tesseract-OCR", "tesseract.exe"),
        ("%ProgramFiles(x86)%", "Tesseract-OCR", "tesseract.exe"),
        ("%LOCALAPPDATA%", "Programs", "Tesseract-OCR", "tesseract.exe"),
    ),
}


def resolve_executable(name: str) -> str:
    if Path(name).name != name:
        return name
    found = shutil.which(name)
    if found is not None:
        return found
    sibling = _interpreter_sibling(name)
    if sibling is not None:
        return str(sibling)
    native = _windows_native_install(name)
    if native is not None:
        return str(native)
    return name


def _interpreter_sibling(name: str) -> Path | None:
    directory = Path(sys.executable).parent
    if sys.platform == "win32":
        suffixes = ("",) if name.lower().endswith(".exe") else _WINDOWS_SUFFIXES
    else:
        suffixes = ("",)
    for suffix in suffixes:
        candidate = directory / f"{name}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def _windows_native_install(name: str) -> Path | None:
    if sys.platform != "win32":
        return None
    for parts in _WINDOWS_NATIVE_INSTALLS.get(name, ()):
        candidate = Path(_expand_windows_vars(parts[0]), *parts[1:])
        if candidate.is_file():
            return candidate
    return None


def _expand_windows_vars(value: str) -> str:
    expanded = os.path.expandvars(value)
    if expanded == value:
        return ntpath.expandvars(value)
    return expanded
