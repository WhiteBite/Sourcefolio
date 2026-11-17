from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from sourcefolio.adapters.llm import openai_vision
from sourcefolio.adapters.llm.openai_vision import (
    OpenAIVisionClient,
    OpenAIVisionConfig,
    VisionClientError,
)


class FakeResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self, limit: int) -> bytes:
        return self._body

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def client(*, max_tokens: int | None = None) -> OpenAIVisionClient:
    return OpenAIVisionClient(
        OpenAIVisionConfig(
            base_url="http://gateway",
            api_key="secret",
            model="vision-model",
            max_tokens=max_tokens,
        )
    )


def test_describe_sends_the_image_as_a_data_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        assert isinstance(request.data, bytes)
        captured["body"] = json.loads(request.data)
        return FakeResponse({"choices": [{"message": {"content": "reading"}}]})

    monkeypatch.setattr(openai_vision.urllib.request, "urlopen", fake_urlopen)

    text = client(max_tokens=1500).describe(
        b"\xff\xd8binary",
        media_type="image/jpeg",
        prompt="read the frame",
    )

    assert text == "reading"
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["model"] == "vision-model"
    assert body["max_tokens"] == 1500
    content = body["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "read the frame"}
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_describe_reports_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        raise urllib.error.HTTPError("http://gateway", 429, "too many", {}, None)

    monkeypatch.setattr(openai_vision.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(VisionClientError, match="status 429"):
        client().describe(b"frame", media_type="image/jpeg", prompt="read")


def test_describe_rejects_an_empty_image() -> None:
    with pytest.raises(VisionClientError, match="image is empty"):
        client().describe(b"", media_type="image/jpeg", prompt="read")


def test_config_rejects_non_positive_max_tokens() -> None:
    with pytest.raises(ValueError, match="max_tokens must be positive"):
        OpenAIVisionConfig(base_url="http://gateway", api_key="secret", model="m", max_tokens=0)
