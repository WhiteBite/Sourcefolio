from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

from sourcefolio.application.quickstart import shell_command
from sourcefolio.domain.common import ContractModel, NonEmptyStr

DEFAULT_TASK_NAME = "SourcefolioRefresh"

RunnerResult = tuple[int, str]


class SchedulePaths(ContractModel):
    archive_dir: NonEmptyStr = "data/archive"
    control_db: NonEmptyStr = "data/control/capture.sqlite3"
    derived_dir: NonEmptyStr = "data/derived"
    vault: NonEmptyStr = "data/vault"
    projects: NonEmptyStr = "data/projects.json"


class ScheduleResult(ContractModel):
    schema_version: Literal["schedule-result/v1"] = "schedule-result/v1"
    action: Literal["install", "uninstall"]
    platform: NonEmptyStr
    task_name: NonEmptyStr
    scheduler_command: tuple[NonEmptyStr, ...]
    scheduler_command_line: NonEmptyStr
    refresh_command: tuple[NonEmptyStr, ...] | None = None
    refresh_command_line: NonEmptyStr | None = None
    installed: bool
    dry_run: bool
    detail: str
    ok: bool = True


def default_runner(arguments: Sequence[str]) -> RunnerResult:
    completed = subprocess.run(
        list(arguments),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    return completed.returncode, output.strip()


def build_refresh_command(
    paths: SchedulePaths,
    *,
    python_executable: str | None = None,
    extra_args: Sequence[str] = (),
) -> tuple[str, ...]:
    executable = python_executable or sys.executable
    return (
        executable,
        "-m",
        "sourcefolio",
        "refresh",
        "--archive-dir",
        str(Path(paths.archive_dir)),
        "--control-db",
        str(Path(paths.control_db)),
        "--derived-dir",
        str(Path(paths.derived_dir)),
        "--vault",
        str(Path(paths.vault)),
        "--projects",
        str(Path(paths.projects)),
        *tuple(extra_args),
    )


def build_schtasks_create_command(
    *,
    task_name: str,
    interval_minutes: int,
    refresh_command: Sequence[str],
) -> tuple[str, ...]:
    if interval_minutes < 1:
        raise ValueError("interval_minutes must be at least 1")
    return (
        "schtasks",
        "/create",
        "/tn",
        task_name,
        "/tr",
        shell_command(tuple(refresh_command)),
        "/sc",
        "minute",
        "/mo",
        str(interval_minutes),
        "/f",
    )


def build_schtasks_delete_command(*, task_name: str) -> tuple[str, ...]:
    return ("schtasks", "/delete", "/tn", task_name, "/f")


def build_cron_instructions(
    *,
    interval_minutes: int,
    refresh_command: Sequence[str],
) -> str:
    if interval_minutes < 1:
        raise ValueError("interval_minutes must be at least 1")
    line = f"*/{interval_minutes} * * * * {shell_command(tuple(refresh_command))}"
    return (
        "Windows Task Scheduler недоступен на этой платформе; добавьте строку в crontab "
        "(crontab -e):\n" + line
    )


def install_schedule(
    *,
    interval_minutes: int,
    paths: SchedulePaths | None = None,
    task_name: str = DEFAULT_TASK_NAME,
    python_executable: str | None = None,
    extra_args: Sequence[str] = (),
    dry_run: bool = False,
    platform: str | None = None,
    runner: Callable[[Sequence[str]], RunnerResult] = default_runner,
) -> ScheduleResult:
    if interval_minutes < 1:
        raise ValueError("interval_minutes must be at least 1")
    resolved_platform = sys.platform if platform is None else platform
    resolved_paths = SchedulePaths() if paths is None else paths
    refresh_command = build_refresh_command(
        resolved_paths,
        python_executable=python_executable,
        extra_args=extra_args,
    )
    refresh_line = shell_command(refresh_command)

    if resolved_platform != "win32":
        detail = build_cron_instructions(
            interval_minutes=interval_minutes,
            refresh_command=refresh_command,
        )
        return ScheduleResult(
            action="install",
            platform=resolved_platform,
            task_name=task_name,
            scheduler_command=(refresh_command[0],),
            scheduler_command_line=detail,
            refresh_command=tuple(refresh_command),
            refresh_command_line=refresh_line,
            installed=False,
            dry_run=True,
            detail=detail,
        )

    scheduler_command = build_schtasks_create_command(
        task_name=task_name,
        interval_minutes=interval_minutes,
        refresh_command=refresh_command,
    )
    scheduler_line = shell_command(scheduler_command)
    if dry_run:
        return ScheduleResult(
            action="install",
            platform=resolved_platform,
            task_name=task_name,
            scheduler_command=scheduler_command,
            scheduler_command_line=scheduler_line,
            refresh_command=tuple(refresh_command),
            refresh_command_line=refresh_line,
            installed=False,
            dry_run=True,
            detail="dry-run: команда не выполнялась",
        )

    code, output = runner(scheduler_command)
    installed = code == 0
    detail = output or ("schtasks завершился без вывода" if installed else "schtasks failed")
    return ScheduleResult(
        action="install",
        platform=resolved_platform,
        task_name=task_name,
        scheduler_command=scheduler_command,
        scheduler_command_line=scheduler_line,
        refresh_command=tuple(refresh_command),
        refresh_command_line=refresh_line,
        installed=installed,
        dry_run=False,
        detail=detail,
        ok=installed,
    )


def uninstall_schedule(
    *,
    task_name: str = DEFAULT_TASK_NAME,
    dry_run: bool = False,
    platform: str | None = None,
    runner: Callable[[Sequence[str]], RunnerResult] = default_runner,
) -> ScheduleResult:
    resolved_platform = sys.platform if platform is None else platform
    scheduler_command = build_schtasks_delete_command(task_name=task_name)
    scheduler_line = shell_command(scheduler_command)

    if resolved_platform != "win32":
        detail = (
            "Windows Task Scheduler недоступен на этой платформе; "
            "удалите строку refresh из crontab вручную (crontab -e)."
        )
        return ScheduleResult(
            action="uninstall",
            platform=resolved_platform,
            task_name=task_name,
            scheduler_command=scheduler_command,
            scheduler_command_line=scheduler_line,
            installed=False,
            dry_run=True,
            detail=detail,
        )

    if dry_run:
        return ScheduleResult(
            action="uninstall",
            platform=resolved_platform,
            task_name=task_name,
            scheduler_command=scheduler_command,
            scheduler_command_line=scheduler_line,
            installed=False,
            dry_run=True,
            detail="dry-run: команда не выполнялась",
        )

    code, output = runner(scheduler_command)
    removed = code == 0
    return ScheduleResult(
        action="uninstall",
        platform=resolved_platform,
        task_name=task_name,
        scheduler_command=scheduler_command,
        scheduler_command_line=scheduler_line,
        installed=False,
        dry_run=False,
        detail=output or ("задача удалена" if removed else "schtasks failed"),
        ok=removed,
    )
