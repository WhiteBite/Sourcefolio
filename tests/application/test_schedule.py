from __future__ import annotations

from collections.abc import Sequence

import pytest

from sourcefolio.application.schedule import (
    DEFAULT_TASK_NAME,
    RunnerResult,
    SchedulePaths,
    build_cron_instructions,
    build_refresh_command,
    build_schtasks_create_command,
    install_schedule,
    uninstall_schedule,
)


class RecordingRunner:
    def __init__(self, code: int = 0, output: str = "OK") -> None:
        self.calls: list[list[str]] = []
        self._code = code
        self._output = output

    def __call__(self, arguments: Sequence[str]) -> RunnerResult:
        self.calls.append(list(arguments))
        return self._code, self._output


def test_build_refresh_command_contains_refresh_and_paths() -> None:
    command = build_refresh_command(SchedulePaths(), python_executable="python")
    assert command[:4] == ("python", "-m", "sourcefolio", "refresh")
    assert "--archive-dir" in command
    assert "--control-db" in command
    assert "--vault" in command


def test_schtasks_create_command_shape() -> None:
    command = build_schtasks_create_command(
        task_name="DemoTask",
        interval_minutes=30,
        refresh_command=("python", "-m", "sourcefolio", "refresh"),
    )
    assert command[:4] == ("schtasks", "/create", "/tn", "DemoTask")
    assert "/sc" in command and "minute" in command
    assert command[command.index("/mo") + 1] == "30"


def test_install_dry_run_does_not_invoke_runner() -> None:
    runner = RecordingRunner()
    result = install_schedule(
        interval_minutes=15,
        platform="win32",
        dry_run=True,
        runner=runner,
    )
    assert result.installed is False
    assert result.dry_run is True
    assert runner.calls == []
    assert result.scheduler_command[0] == "schtasks"
    assert "/create" in result.scheduler_command
    assert result.refresh_command is not None
    assert "refresh" in result.refresh_command_line


def test_install_invokes_schtasks_through_runner() -> None:
    runner = RecordingRunner(code=0, output="SUCCESS: task created")
    result = install_schedule(
        interval_minutes=15,
        platform="win32",
        dry_run=False,
        runner=runner,
    )
    assert result.installed is True
    assert len(runner.calls) == 1
    invocation = runner.calls[0]
    assert invocation[0] == "schtasks"
    assert "/create" in invocation
    assert invocation[invocation.index("/tn") + 1] == DEFAULT_TASK_NAME
    tr_value = invocation[invocation.index("/tr") + 1]
    assert "refresh" in tr_value


def test_install_reports_runner_failure() -> None:
    runner = RecordingRunner(code=1, output="ERROR: access denied")
    result = install_schedule(
        interval_minutes=15,
        platform="win32",
        dry_run=False,
        runner=runner,
    )
    assert result.installed is False
    assert "access denied" in result.detail


def test_install_on_posix_returns_cron_instructions() -> None:
    runner = RecordingRunner()
    result = install_schedule(
        interval_minutes=20,
        platform="linux",
        dry_run=False,
        runner=runner,
    )
    assert result.installed is False
    assert runner.calls == []
    assert "crontab" in result.detail
    assert "*/20 * * * *" in result.detail


def test_uninstall_dry_run() -> None:
    runner = RecordingRunner()
    result = uninstall_schedule(platform="win32", dry_run=True, runner=runner)
    assert runner.calls == []
    assert "/delete" in result.scheduler_command
    assert result.scheduler_command[result.scheduler_command.index("/tn") + 1] == (
        DEFAULT_TASK_NAME
    )


def test_uninstall_invokes_runner() -> None:
    runner = RecordingRunner(code=0, output="SUCCESS")
    result = uninstall_schedule(platform="win32", dry_run=False, runner=runner)
    assert len(runner.calls) == 1
    assert "/delete" in runner.calls[0]
    assert result.detail == "SUCCESS"


def test_uninstall_on_posix_is_manual_instruction() -> None:
    runner = RecordingRunner()
    result = uninstall_schedule(platform="darwin", dry_run=False, runner=runner)
    assert runner.calls == []
    assert "crontab" in result.detail


def test_interval_must_be_positive() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        install_schedule(interval_minutes=0, platform="win32", dry_run=True)
    with pytest.raises(ValueError, match="at least 1"):
        build_cron_instructions(interval_minutes=0, refresh_command=("echo",))
