from __future__ import annotations

import importlib.metadata
import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from sourcefolio.adapters.executables import resolve_executable
from sourcefolio.application.doctor import DoctorCheck

_PROBE_TIMEOUT_SECONDS = 10
_MAX_OUTPUT_CHARS = 200
_TOOL_HINTS = {
    "gallery-dl": 'pip install -e ".[slides]"',
    "yt-dlp": 'pip install -e ".[media]"',
    "tesseract": "install Tesseract, Windows: winget install UB-Mannheim.TesseractOCR",
}
_LANGUAGE_TOKEN = re.compile(r"^[a-z0-9_]+$")


class SubprocessToolProbe:
    def interpreter(self) -> DoctorCheck:
        version = sys.version.split()[0]
        supported = sys.version_info >= (3, 12)
        return DoctorCheck(
            name="python",
            status="ok" if supported else "missing",
            detail=f"{version} at {sys.executable}",
            hint=None if supported else "install Python 3.12 or newer",
            required=True,
        )

    def tool(
        self,
        name: str,
        *,
        extra: str,
        languages: tuple[str, ...] = (),
    ) -> DoctorCheck:
        hint = _TOOL_HINTS.get(name, f'pip install -e ".[{extra}]"')
        resolved = resolve_executable(name)
        if not Path(resolved).is_file() and shutil.which(resolved) is None:
            return DoctorCheck(name=name, status="missing", detail="not found", hint=hint)
        version = self._probe_version(resolved)
        if version is None:
            return DoctorCheck(
                name=name,
                status="degraded",
                detail=f"found {resolved} but --version failed",
                hint=hint,
            )
        detail = f"{resolved} ({version})"
        if not languages:
            return DoctorCheck(name=name, status="ok", detail=detail)
        available = self._probe_languages(resolved)
        if available is None:
            return DoctorCheck(
                name=name,
                status="degraded",
                detail=f"{detail}; --list-langs failed",
                hint="pass --tessdata-dir or install the matching .traineddata",
            )
        missing = tuple(language for language in languages if language not in available)
        if missing:
            return DoctorCheck(
                name=name,
                status="degraded",
                detail=f"{detail}; missing language data: {', '.join(missing)}",
                hint="pass --tessdata-dir or install the matching .traineddata",
            )
        return DoctorCheck(name=name, status="ok", detail=detail)

    def module(self, name: str, *, extra: str) -> DoctorCheck:
        hint = f'pip install -e ".[{extra}]"'
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            spec = None
        if spec is None:
            return DoctorCheck(name=name, status="missing", detail="not importable", hint=hint)
        try:
            version = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            version = "unknown"
        return DoctorCheck(name=name, status="ok", detail=version)

    @staticmethod
    def _probe_version(executable: str) -> str | None:
        output = _run_probe((executable, "--version"))
        if output is None:
            return None
        for line in output.splitlines():
            candidate = line.strip()
            if candidate:
                return candidate[:_MAX_OUTPUT_CHARS]
        return None

    @staticmethod
    def _probe_languages(executable: str) -> frozenset[str] | None:
        output = _run_probe((executable, "--list-langs"))
        if output is None:
            return None
        languages: set[str] = set()
        for line in output.splitlines():
            candidate = line.strip()
            if not candidate or ":" in candidate:
                continue
            token = candidate.split()[-1].lower()
            if _LANGUAGE_TOKEN.fullmatch(token):
                languages.add(token)
        return frozenset(languages)


class FileSystemEnvironmentProbe:
    def directory(self, label: str, path: Path, *, required: bool) -> DoctorCheck:
        if path.is_dir():
            return DoctorCheck(name=label, status="ok", detail=str(path), required=required)
        return DoctorCheck(
            name=label,
            status="missing",
            detail=f"not found: {path}",
            hint="create it or pass the matching flag",
            required=required,
        )

    def file(self, label: str, path: Path, *, required: bool) -> DoctorCheck:
        if path.is_file():
            return DoctorCheck(name=label, status="ok", detail=str(path), required=required)
        return DoctorCheck(
            name=label,
            status="missing",
            detail=f"not found: {path}",
            hint="create it or pass the matching flag",
            required=required,
        )

    def env(self, *names: str) -> bool:
        return all(os.environ.get(name) for name in names)


def _run_probe(command: tuple[str, ...]) -> str | None:
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="replace")[: _MAX_OUTPUT_CHARS * 8]
