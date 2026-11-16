from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

CheckStatus = Literal["ok", "degraded", "missing"]


@dataclass(frozen=True)
class DoctorCheck:
    name: str
    status: CheckStatus
    detail: str
    hint: str | None = None
    required: bool = False


@dataclass(frozen=True)
class DoctorReport:
    runtime: tuple[DoctorCheck, ...]
    tools: tuple[DoctorCheck, ...]
    data: tuple[DoctorCheck, ...]

    @property
    def checks(self) -> tuple[DoctorCheck, ...]:
        return self.runtime + self.tools + self.data

    @property
    def missing(self) -> tuple[DoctorCheck, ...]:
        return tuple(check for check in self.checks if check.status == "missing")

    @property
    def degraded(self) -> tuple[DoctorCheck, ...]:
        return tuple(check for check in self.checks if check.status == "degraded")

    @property
    def blocking(self) -> tuple[DoctorCheck, ...]:
        return tuple(check for check in self.checks if check.required and check.status != "ok")


class ToolProbe(Protocol):
    def interpreter(self) -> DoctorCheck: ...

    def tool(
        self,
        name: str,
        *,
        extra: str,
        languages: tuple[str, ...] = (),
    ) -> DoctorCheck: ...

    def module(self, name: str, *, extra: str) -> DoctorCheck: ...


class EnvironmentProbe(Protocol):
    def directory(self, label: str, path: Path, *, required: bool) -> DoctorCheck: ...

    def file(self, label: str, path: Path, *, required: bool) -> DoctorCheck: ...

    def env(self, *names: str) -> bool: ...


class Doctor:
    def __init__(
        self,
        *,
        tools: ToolProbe,
        environment: EnvironmentProbe,
        archive_dir: Path,
        derived_dir: Path,
        vault: Path,
        projects: Path,
        llm_config: Path,
        languages: tuple[str, ...],
    ) -> None:
        self._tools = tools
        self._environment = environment
        self._archive_dir = archive_dir
        self._derived_dir = derived_dir
        self._vault = vault
        self._projects = projects
        self._llm_config = llm_config
        self._languages = languages

    def build(self) -> DoctorReport:
        return DoctorReport(
            runtime=(self._tools.interpreter(),),
            tools=(
                self._tools.tool("gallery-dl", extra="slides"),
                self._tools.tool("yt-dlp", extra="media"),
                self._tools.tool("tesseract", extra="native", languages=self._languages),
                self._tools.module("curl_cffi", extra="media"),
                self._tools.module("mcp", extra="mcp"),
            ),
            data=(
                self._environment.directory("archive", self._archive_dir, required=True),
                self._environment.directory("derived", self._derived_dir, required=False),
                self._environment.directory("vault", self._vault, required=False),
                self._environment.file("projects", self._projects, required=False),
                self._llm_check(),
            ),
        )

    def _llm_check(self) -> DoctorCheck:
        if self._environment.env("EV_LLM_BASE_URL", "EV_LLM_API_KEY"):
            return DoctorCheck(
                name="llm config",
                status="ok",
                detail="environment variables EV_LLM_BASE_URL and EV_LLM_API_KEY",
            )
        return self._environment.file("llm config", self._llm_config, required=False)


def doctor_to_dict(report: DoctorReport) -> dict[str, object]:
    def as_dict(check: DoctorCheck) -> dict[str, object]:
        return {
            "name": check.name,
            "status": check.status,
            "detail": check.detail,
            "hint": check.hint,
            "required": check.required,
        }

    return {
        "ok": not report.blocking,
        "runtime": [as_dict(check) for check in report.runtime],
        "tools": [as_dict(check) for check in report.tools],
        "data": [as_dict(check) for check in report.data],
        "missing": [check.name for check in report.missing],
        "degraded": [check.name for check in report.degraded],
        "blocking": [check.name for check in report.blocking],
    }


def render_doctor_markdown(report: DoctorReport) -> str:
    lines = ["# Doctor", "", f"Overall: {'OK' if not report.blocking else 'BLOCKED'}", ""]
    for title, checks in (
        ("Runtime", report.runtime),
        ("Tools", report.tools),
        ("Data", report.data),
    ):
        lines.append(f"## {title}")
        lines.append("")
        for check in checks:
            lines.append(f"- **{check.name}**: {check.status} - {check.detail}")
            if check.hint is not None:
                lines.append(f"  hint: {check.hint}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
