from typing import Any

__version__: str

class WhisperModel:
    def __init__(
        self,
        model_size_or_path: str,
        *,
        device: str = ...,
        compute_type: str = ...,
        cpu_threads: int = ...,
        num_workers: int = ...,
    ) -> None: ...
    def transcribe(
        self,
        audio: str,
        *,
        language: str | None = ...,
        beam_size: int = ...,
        vad_filter: bool = ...,
    ) -> tuple[Any, Any]: ...

class BatchedInferencePipeline:
    def __init__(self, model: WhisperModel) -> None: ...
    def transcribe(
        self,
        audio: str,
        *,
        language: str | None = ...,
        beam_size: int = ...,
        vad_filter: bool = ...,
        batch_size: int = ...,
    ) -> tuple[Any, Any]: ...
