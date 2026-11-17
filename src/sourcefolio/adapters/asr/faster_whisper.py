from __future__ import annotations

import importlib.util
import os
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


class _BatchedWhisperModel(Protocol):
    def transcribe(
        self,
        audio: str,
        *,
        language: str | None,
        beam_size: int,
        vad_filter: bool,
        batch_size: int,
    ) -> tuple[Iterable[_WhisperSegment], object]: ...


class TranscriptionError(Exception):
    """A transcription failure whose message is safe to persist."""


@dataclass(frozen=True)
class FasterWhisperConfig:
    model_size: str = "small"
    device: str = "auto"
    compute_type: str = "auto"
    language: str | None = None
    beam_size: int = 5
    batch_size: int = 8
    cpu_threads: int = 0
    num_workers: int = 1
    fallback_to_cpu: bool = True
    temp_root: Path = Path("data/tmp/asr")
    max_media_bytes: int = 512 * 1024**2

    def __post_init__(self) -> None:
        if self.beam_size < 1:
            raise ValueError("beam_size must be positive")
        if self.batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if self.cpu_threads < 0:
            raise ValueError("cpu_threads cannot be negative")
        if self.num_workers < 1:
            raise ValueError("num_workers must be at least 1")
        if self.max_media_bytes < 1:
            raise ValueError("max_media_bytes must be positive")


def nvidia_library_paths() -> tuple[Path, ...]:
    spec = importlib.util.find_spec("nvidia")
    if spec is None or not spec.submodule_search_locations:
        return ()
    root = Path(next(iter(spec.submodule_search_locations)))
    return tuple(
        root / name / "bin"
        for name in ("cublas", "cudnn", "cuda_nvrtc")
        if (root / name / "bin").is_dir()
    )


class FasterWhisperTranscriber:
    """Speech-to-text through faster-whisper; GPU is used when its libraries resolve."""

    def __init__(self, config: FasterWhisperConfig | None = None) -> None:
        self._config = config or FasterWhisperConfig()
        self._config.temp_root.mkdir(parents=True, exist_ok=True)
        self._model: _WhisperModel | None = None
        self._batched: _BatchedWhisperModel | None = None
        self._version: str | None = None
        self._active_device: str | None = None
        self._active_compute_type: str | None = None
        self._limitations: tuple[str, ...] = ()

    def prepare(self) -> None:
        if self._model is not None:
            return
        try:
            import faster_whisper
            from faster_whisper import BatchedInferencePipeline, WhisperModel
        except ImportError as exc:
            raise TranscriptionError(
                'faster-whisper is not installed; run pip install -e ".[asr]"'
            ) from exc
        self._version = getattr(faster_whisper, "__version__", None)
        for path in nvidia_library_paths():
            os.environ["PATH"] = f"{path}{os.pathsep}{os.environ.get('PATH', '')}"
        last_error: Exception | None = None
        for device, compute_type in self._attempts():
            try:
                model = WhisperModel(
                    self._config.model_size,
                    device=device,
                    compute_type=compute_type,
                    cpu_threads=self._config.cpu_threads,
                    num_workers=self._config.num_workers,
                )
                if self._config.batch_size > 1:
                    self._batched = BatchedInferencePipeline(model)
                else:
                    self._model = model
            except Exception as exc:
                last_error = exc
                continue
            self._active_device = device
            self._active_compute_type = compute_type
            if device != self._requested_device():
                self._limitations = ("gpu unavailable, transcribed on cpu",)
            return
        raise TranscriptionError(
            f"faster-whisper model failed to load: {type(last_error).__name__}"
        ) from last_error

    def _requested_device(self) -> str:
        return "cuda" if self._config.device == "auto" else self._config.device

    def _attempts(self) -> tuple[tuple[str, str], ...]:
        device = self._config.device
        compute = self._config.compute_type
        if device == "auto":
            return (("cuda", "float16"), ("cpu", "int8"))
        if compute == "auto":
            compute = "float16" if device == "cuda" else "int8"
        if self._config.fallback_to_cpu and device == "cuda":
            return ((device, compute), ("cpu", "int8"))
        return ((device, compute),)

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
            "device": self._active_device or self._config.device,
            "compute_type": self._active_compute_type or self._config.compute_type,
            "language": self._config.language,
            "beam_size": self._config.beam_size,
            "batch_size": self._config.batch_size,
        }

    @property
    def limitations(self) -> tuple[str, ...]:
        return self._limitations

    def transcribe(self, content: BinaryIO) -> tuple[TranscriptSegment, ...]:
        self.prepare()
        model = self._model
        batched = self._batched
        if model is None and batched is None:
            raise TranscriptionError("transcription model is not loaded")
        with tempfile.TemporaryDirectory(
            dir=self._config.temp_root,
            prefix="asr-",
        ) as temporary_directory:
            media_path = Path(temporary_directory) / "media.mp4"
            self._write_bounded(content, media_path)
            try:
                if batched is not None:
                    segments, _info = batched.transcribe(
                        str(media_path),
                        language=self._config.language,
                        beam_size=self._config.beam_size,
                        vad_filter=True,
                        batch_size=self._config.batch_size,
                    )
                elif model is None:
                    raise TranscriptionError("transcription model is not loaded")
                else:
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
