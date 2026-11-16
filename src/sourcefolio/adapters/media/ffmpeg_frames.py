from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from sourcefolio.adapters.executables import resolve_executable
from sourcefolio.application.frames_ocr import Frame

_CHUNK_SIZE = 1024 * 1024
_FRAME_PATTERN = "frame-%04d.jpg"


class FrameExtractionError(Exception):
    """A frame extraction failure whose message is safe to persist."""


@dataclass(frozen=True)
class FfmpegFrameConfig:
    executable: str = "ffmpeg"
    temp_root: Path = Path("data/tmp/frames")
    timeout_seconds: float = 180.0
    max_frame_bytes: int = 8 * 1024**2
    max_video_bytes: int = 512 * 1024**2

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("frame extraction timeout must be positive")
        if min(self.max_frame_bytes, self.max_video_bytes) < 1:
            raise ValueError("frame byte limits must be positive")


class FfmpegFrameExtractor:
    """Sample one frame per interval with ffmpeg and return their JPEG bytes."""

    def __init__(self, config: FfmpegFrameConfig | None = None) -> None:
        self._config = config or FfmpegFrameConfig()
        self._config.temp_root.mkdir(parents=True, exist_ok=True)
        self._executable = resolve_executable(self._config.executable)

    def extract(
        self,
        content: BinaryIO,
        *,
        interval_seconds: float,
        max_frames: int,
    ) -> tuple[Frame, ...]:
        if interval_seconds <= 0 or max_frames < 1:
            raise FrameExtractionError("invalid frame sampling settings")
        with tempfile.TemporaryDirectory(
            dir=self._config.temp_root,
            prefix="frames-",
        ) as temporary_directory:
            directory = Path(temporary_directory)
            video_path = directory / "input.mp4"
            self._write_video(content, video_path)
            command = (
                self._executable,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-i",
                str(video_path),
                "-vf",
                f"fps=1/{interval_seconds:g}",
                "-frames:v",
                str(max_frames),
                "-q:v",
                "3",
                str(directory / _FRAME_PATTERN),
            )
            self._run(command, directory)
            frames: list[Frame] = []
            for index, path in enumerate(sorted(directory.glob("frame-*.jpg")), start=1):
                size = path.stat().st_size
                if size == 0 or size > self._config.max_frame_bytes:
                    continue
                start = (index - 1) * interval_seconds
                frames.append(
                    Frame(
                        start_seconds=start,
                        end_seconds=start + interval_seconds,
                        image=path.read_bytes(),
                    )
                )
            return tuple(frames)

    def _write_video(self, content: BinaryIO, path: Path) -> None:
        total = 0
        with path.open("wb") as output:
            while chunk := content.read(_CHUNK_SIZE):
                total += len(chunk)
                if total > self._config.max_video_bytes:
                    raise FrameExtractionError("video exceeds the configured byte limit")
                output.write(chunk)
        if total == 0:
            raise FrameExtractionError("video artifact is empty")

    def _run(self, command: tuple[str, ...], directory: Path) -> None:
        log_path = directory / "ffmpeg.log"
        try:
            with log_path.open("wb") as log:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                try:
                    process.wait(timeout=self._config.timeout_seconds)
                except subprocess.TimeoutExpired:
                    self._kill_process(process)
                    raise FrameExtractionError("ffmpeg frame extraction timed out") from None
        except OSError as exc:
            raise FrameExtractionError("unable to start ffmpeg executable") from exc
        if process.returncode != 0:
            raise FrameExtractionError(f"ffmpeg exited with status {process.returncode}")

    @staticmethod
    def _kill_process(process: subprocess.Popen[bytes]) -> None:
        if process.returncode is not None:
            return
        try:
            if sys.platform != "win32":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                subprocess.run(
                    ("taskkill", "/F", "/T", "/PID", str(process.pid)),
                    capture_output=True,
                    check=False,
                )
        except ProcessLookupError:
            pass
        process.wait()
