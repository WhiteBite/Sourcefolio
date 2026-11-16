from __future__ import annotations

import json
from pathlib import Path

from sourcefolio import cli
from sourcefolio.application.doctor import DoctorCheck
from sourcefolio.cli import main


class FakeToolProbe:
    tool_status = "ok"

    def interpreter(self) -> DoctorCheck:
        return DoctorCheck(name="python", status="ok", detail="3.12.10", required=True)

    def tool(
        self,
        name: str,
        *,
        extra: str,
        languages: tuple[str, ...] = (),
    ) -> DoctorCheck:
        return DoctorCheck(name=name, status=self.tool_status, detail=extra)

    def module(self, name: str, *, extra: str) -> DoctorCheck:
        return DoctorCheck(name=name, status="ok", detail=extra)


class FakeEnvironmentProbe:
    def directory(self, label: str, path: Path, *, required: bool) -> DoctorCheck:
        return DoctorCheck(name=label, status="ok", detail=str(path), required=required)

    def file(self, label: str, path: Path, *, required: bool) -> DoctorCheck:
        return DoctorCheck(name=label, status="ok", detail=str(path), required=required)

    def env(self, *names: str) -> bool:
        return False


def arguments(*extra: str) -> list[str]:
    return ["doctor", *extra]


def test_doctor_runs_with_defaults(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "SubprocessToolProbe", FakeToolProbe)
    monkeypatch.setattr(cli, "FileSystemEnvironmentProbe", FakeEnvironmentProbe)

    assert main(arguments()) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["ok"] is True
    assert [check["name"] for check in output["runtime"]] == ["python"]
    assert [check["name"] for check in output["tools"]] == [
        "gallery-dl",
        "yt-dlp",
        "tesseract",
        "curl_cffi",
        "mcp",
    ]
    assert output["missing"] == []
    assert output["blocking"] == []


def test_doctor_degrades_without_blocking(tmp_path: Path, capsys, monkeypatch) -> None:
    class DegradedProbe(FakeToolProbe):
        tool_status = "degraded"

    monkeypatch.setattr(cli, "SubprocessToolProbe", DegradedProbe)
    monkeypatch.setattr(cli, "FileSystemEnvironmentProbe", FakeEnvironmentProbe)

    assert main(arguments()) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["degraded"] == ["gallery-dl", "yt-dlp", "tesseract"]
    assert output["ok"] is True


def test_doctor_exits_one_on_missing_required_path(
    tmp_path: Path,
    capsys,
    monkeypatch,
) -> None:
    class MissingArchiveProbe(FakeEnvironmentProbe):
        def directory(self, label: str, path: Path, *, required: bool) -> DoctorCheck:
            status = "missing" if required else "ok"
            return DoctorCheck(name=label, status=status, detail=str(path), required=required)

    monkeypatch.setattr(cli, "SubprocessToolProbe", FakeToolProbe)
    monkeypatch.setattr(cli, "FileSystemEnvironmentProbe", MissingArchiveProbe)

    assert main(arguments()) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["ok"] is False
    assert output["blocking"] == ["archive"]


def test_doctor_markdown_format(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(cli, "SubprocessToolProbe", FakeToolProbe)
    monkeypatch.setattr(cli, "FileSystemEnvironmentProbe", FakeEnvironmentProbe)

    assert main(arguments("--format", "markdown")) == 0
    output = capsys.readouterr().out
    assert output.startswith("# Doctor")
    assert "Overall: OK" in output
    assert not output.lstrip().startswith("{")


def test_doctor_uses_configured_language(tmp_path: Path, capsys, monkeypatch) -> None:
    captured: list[tuple[str, ...]] = []

    class RecordingToolProbe(FakeToolProbe):
        def tool(
            self,
            name: str,
            *,
            extra: str,
            languages: tuple[str, ...] = (),
        ) -> DoctorCheck:
            if name == "tesseract":
                captured.append(languages)
            return DoctorCheck(name=name, status="ok", detail=extra)

    monkeypatch.setattr(cli, "SubprocessToolProbe", RecordingToolProbe)
    monkeypatch.setattr(cli, "FileSystemEnvironmentProbe", FakeEnvironmentProbe)

    assert main(arguments("--language", "eng+deu")) == 0

    assert captured == [("eng", "deu")]
