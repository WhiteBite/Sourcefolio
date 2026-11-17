from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field


class VisionClientError(RuntimeError):
    """A safe vision failure; the api key is never included in the message."""


@dataclass(frozen=True)
class OpenAIVisionConfig:
    base_url: str
    api_key: str = field(repr=False)
    model: str
    timeout_seconds: float = 120.0
    max_response_bytes: int = 4 * 1024**2
    temperature: float = 0.0
    max_tokens: int | None = None

    def __post_init__(self) -> None:
        if not self.base_url.strip():
            raise ValueError("base_url is required")
        if not self.api_key.strip():
            raise ValueError("api_key is required")
        if not self.model.strip():
            raise ValueError("model is required")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout must be positive")
        if self.max_response_bytes < 1:
            raise ValueError("max_response_bytes must be positive")
        if self.max_tokens is not None and self.max_tokens < 1:
            raise ValueError("max_tokens must be positive")


def _content(raw: bytes) -> str:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VisionClientError("vision response is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise VisionClientError("vision response is not a JSON object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise VisionClientError("vision response has no choices")
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    text = message.get("content") if isinstance(message, dict) else None
    if not isinstance(text, str):
        raise VisionClientError("vision response has no message content")
    return text


class OpenAIVisionClient:
    """OpenAI-compatible chat client that sends one image as a data URI."""

    def __init__(self, config: OpenAIVisionConfig) -> None:
        self._config = config

    def describe(self, image: bytes, *, media_type: str, prompt: str) -> str:
        if not image:
            raise VisionClientError("image is empty")
        encoded = base64.b64encode(image).decode("ascii")
        body: dict[str, object] = {
            "model": self._config.model,
            "temperature": self._config.temperature,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{media_type};base64,{encoded}"},
                        },
                    ],
                }
            ],
        }
        if self._config.max_tokens is not None:
            body["max_tokens"] = self._config.max_tokens
        request = urllib.request.Request(
            self._config.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._config.api_key}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self._config.timeout_seconds) as response:
                raw = response.read(self._config.max_response_bytes + 1)
        except urllib.error.HTTPError as exc:
            raise VisionClientError(f"vision request failed with status {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise VisionClientError("vision request failed: network error") from exc
        if len(raw) > self._config.max_response_bytes:
            raise VisionClientError("vision response exceeds the configured byte limit")
        return _content(raw)
