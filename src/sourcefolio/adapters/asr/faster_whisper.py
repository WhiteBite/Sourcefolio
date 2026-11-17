from __future__ import annotations

import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

from pydantic import JsonValue

from sourcefolio.application.transcribe import TranscriptSegment
from sourcefolio.domain.common import ActorKind, Provenance

_CHUNK_SIZE = 1024 * 1024


class _WhisperSegment(Protocol):
    start: float
    end: float
    text: str


class _WhisperModel(Protocol):
    def transcribe(
        self,
        audio: str,
        *,
        language: str | None,
        beam_size: int,
        vad_filter: bool,
    ) -> tuple[Iterable[_WhisperSegment], object]: ...


class TranscriptionError(Exception):
    """A transcription failure whose message is safe to persist."""


@dataclass(frozen=True)
class FasterWhisperConfig:
    model_size: str = "small"
    device: str = "cpu"
    compute_type: str = "int8"
    language: str | None = None
    beam_size: int = 5
    temp_root: Path = Path("data/tmp/asr")
    max_media_bytes: int = 512 * 1024**2

    def __post_init__(self) -> None:
        if self.beam_size < 1:
            raise ValueError("beam_size must be positive")
        if self.max_media_bytes < 1:
            raise ValueError("max_media_bytes must be positive")


class FasterWhisperTranscriber:
    """Speech-to-text through faster-whisper; the dependency stays optional."""

    def __init__(self, config: FasterWhisperConfig | None = None) -> None:
        self._config = config or FasterWhisperConfig()
        self._config.temp_root.mkdir(parents=True, exist_ok=True)
        self._model: _WhisperModel | None = None
        self._version: str | None = None

    def prepare(self) -> None:
        if self._model is not None:
            return
        try:
            import faster_whisper
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise TranscriptionError(
                'faster-whisper is not installed; run pip install -e ".[asr]"'
            ) from exc
        self._version = getattr(faster_whisper, "__version__", None)
        self._model = WhisperModel(
            self._config.model_size,
            device=self._config.device,
            compute_type=self._config.compute_type,
        )

    @property
    def provenance(self) -> Provenance:
        return Provenance(
            actor_kind=ActorKind.TOOL,
            actor_id="faster-whisper",
            method="local-asr",
            version=self._version or self._config.model_size,
        )

    @property
    def config(self) -> Mapping[str, JsonValue]:
        return {
            "model_size": self._config.model_size,
            "device": self._config.device,
            "compute_type": self._config.compute_type,
            "language": self._config.language,
            "beam_size": self._config.beam_size,
        }

    def transcribe(self, content: BinaryIO) -> tuple[TranscriptSegment, ...]:
        self.prepare()
        model = self._model
        if model is None:
            raise TranscriptionError("transcription model is not loaded")
        with tempfile.TemporaryDirectory(
            dir=self._config.temp_root,
            prefix="asr-",
        ) as temporary_directory:
            media_path = Path(temporary_directory) / "media.bin"
            self._write_bounded(content, media_path)
            try:
                segments, _info = model.transcribe(
                    str(media_path),
                    language=self._config.language,
                    beam_size=self._config.beam_size,
                    vad_filter=True,
                )
                return tuple(
                    TranscriptSegment(
                        start_seconds=float(segment.start),
                        end_seconds=float(segment.end),
                        text=str(segment.text).strip(),
                    )
                    for segment in segments
                )
            except Exception as exc:
                raise TranscriptionError("faster-whisper failed to transcribe media") from exc

    def _write_bounded(self, content: BinaryIO, path: Path) -> None:
        total = 0
        with path.open("wb") as output:
            while chunk := content.read(_CHUNK_SIZE):
                total += len(chunk)
                if total > self._config.max_media_bytes:
                    raise TranscriptionError("media exceeds the configured byte limit")
                output.write(chunk)
        if total == 0:
            raise TranscriptionError("media artifact is empty")
