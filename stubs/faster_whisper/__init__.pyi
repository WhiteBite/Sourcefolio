from typing import Any

__version__: str

class WhisperModel:
    def __init__(
        self,
        model_size_or_path: str,
        *,
        device: str = ...,
        compute_type: str = ...,
    ) -> None: ...
    def transcribe(
        self,
        audio: str,
        *,
        language: str | None = ...,
        beam_size: int = ...,
        vad_filter: bool = ...,
    ) -> tuple[Any, Any]: ...
