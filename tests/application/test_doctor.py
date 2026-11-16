from __future__ import annotations

from pathlib import Path

from sourcefolio.application.doctor import (
    Doctor,
    DoctorCheck,
    doctor_to_dict,
    render_doctor_markdown,
)


class FakeToolProbe:
    def __init__(
        self,
        *,
        interpreter_status: str = "ok",
        tool_status: str = "ok",
        module_status: str = "ok",
    ) -> None:
        self.interpreter_status = interpreter_status
        self.tool_status = tool_status
        self.module_status = module_status
        self.calls: list[tuple[str, str]] = []

    def interpreter(self) -> DoctorCheck:
        return DoctorCheck(
            name="python",
            status=self.interpreter_status,
            detail="3.12.10",
            required=True,
        )

    def tool(
        self,
        name: str,
        *,
        extra: str,
        languages: tuple[str, ...] = (),
    ) -> DoctorCheck:
        self.calls.append(("tool", name))
        return DoctorCheck(name=name, status=self.tool_status, detail=extra, hint="install it")

    def module(self, name: str, *, extra: str) -> DoctorCheck:
        self.calls.append(("module", name))
        return DoctorCheck(name=name, status=self.module_status, detail=extra)


class FakeEnvironmentProbe:
    def __init__(
        self,
        *,
        directory_status: str = "ok",
        file_status: str = "ok",
        env_present: bool = False,
    ) -> None:
        self.directory_status = directory_status
        self.file_status = file_status
        self.env_present = env_present

    def directory(self, label: str, path: Path, *, required: bool) -> DoctorCheck:
        return DoctorCheck(
            name=label,
            status=self.directory_status,
            detail=str(path),
            required=required,
        )

    def file(self, label: str, path: Path, *, required: bool) -> DoctorCheck:
        return DoctorCheck(
            name=label,
            status=self.file_status,
            detail=str(path),
            required=required,
        )

    def env(self, *names: str) -> bool:
        return self.env_present


def doctor(
    tools: FakeToolProbe | None = None,
    environment: FakeEnvironmentProbe | None = None,
) -> Doctor:
    return Doctor(
        tools=tools or FakeToolProbe(),
        environment=environment or FakeEnvironmentProbe(),
        archive_dir=Path("data/archive"),
        derived_dir=Path("data/derived"),
        vault=Path("data/vault"),
        projects=Path("data/projects.json"),
        llm_config=Path("data/llm.json"),
        languages=("eng", "rus"),
    )


def test_build_keeps_runtime_tools_data_order() -> None:
    tools = FakeToolProbe()
    report = doctor(tools).build()

    assert [check.name for check in report.runtime] == ["python"]
    assert [check.name for check in report.tools] == [
        "gallery-dl",
        "yt-dlp",
        "tesseract",
        "curl_cffi",
        "mcp",
    ]
    assert [check.name for check in report.data] == [
        "archive",
        "derived",
        "vault",
        "projects",
        "llm config",
    ]
    assert tools.calls[:3] == [
        ("tool", "gallery-dl"),
        ("tool", "yt-dlp"),
        ("tool", "tesseract"),
    ]


def test_degraded_checks_are_reported_but_do_not_block() -> None:
    report = doctor(FakeToolProbe(tool_status="degraded")).build()

    assert [check.name for check in report.degraded] == [
        "gallery-dl",
        "yt-dlp",
        "tesseract",
    ]
    assert report.missing == ()
    assert report.blocking == ()


def test_missing_optional_tool_is_listed_but_does_not_block() -> None:
    report = doctor(FakeToolProbe(tool_status="missing")).build()

    assert [check.name for check in report.missing][:3] == [
        "gallery-dl",
        "yt-dlp",
        "tesseract",
    ]
    assert report.blocking == ()


def test_missing_archive_blocks() -> None:
    report = doctor(environment=FakeEnvironmentProbe(directory_status="missing")).build()

    assert [check.name for check in report.blocking] == ["archive"]
    assert doctor_to_dict(report)["ok"] is False


def test_missing_interpreter_blocks() -> None:
    report = doctor(FakeToolProbe(interpreter_status="missing")).build()

    assert [check.name for check in report.blocking] == ["python"]


def test_llm_environment_variables_satisfy_config_check() -> None:
    report = doctor(
        environment=FakeEnvironmentProbe(file_status="missing", env_present=True)
    ).build()

    llm = next(check for check in report.data if check.name == "llm config")
    assert llm.status == "ok"
    assert "EV_LLM_BASE_URL" in llm.detail


def test_llm_check_falls_back_to_file() -> None:
    report = doctor().build()

    llm = next(check for check in report.data if check.name == "llm config")
    assert llm.status == "ok"
    assert llm.detail.endswith("llm.json")


def test_doctor_to_dict_shape() -> None:
    document = doctor_to_dict(doctor().build())

    assert set(document) == {
        "ok",
        "runtime",
        "tools",
        "data",
        "missing",
        "degraded",
        "blocking",
    }
    assert document["ok"] is True
    assert [item["name"] for item in document["runtime"]] == ["python"]
    assert document["missing"] == []


def test_markdown_mentions_every_check_and_hint() -> None:
    report = doctor(FakeToolProbe(tool_status="degraded")).build()

    rendered = render_doctor_markdown(report)

    assert "## Runtime" in rendered
    assert "## Tools" in rendered
    assert "## Data" in rendered
    for check in report.checks:
        assert check.name in rendered
    assert "hint: install it" in rendered
    assert "Overall: OK" in rendered


def test_markdown_reports_blocked_overall() -> None:
    report = doctor(environment=FakeEnvironmentProbe(directory_status="missing")).build()

    assert "Overall: BLOCKED" in render_doctor_markdown(report)
