from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from urllib.parse import urlsplit

from sourcefolio.adapters.executables import resolve_executable

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_REFERER = "https://www.tiktok.com/"
_CHUNK_SIZE = 64 * 1024
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


class ImageFetchError(Exception):
    """A single-image download failure whose message is safe to persist."""


def _open_temp_stream() -> IO[bytes]:
    return tempfile.TemporaryFile()


@dataclass(frozen=True)
class SlidesImageConfig:
    timeout_seconds: float = 30.0
    max_bytes: int = 20 * 1024**2
    user_agent: str = _USER_AGENT
    referer: str = _REFERER

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if self.max_bytes < 1:
            raise ValueError("max_bytes must be positive")


class SlidesImageFetcher:
    """Stream one TikTok slideshow image to an anonymous temp file under a byte limit."""

    def __init__(self, config: SlidesImageConfig | None = None) -> None:
        self._config = config or SlidesImageConfig()

    def fetch(self, url: str) -> IO[bytes]:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": self._config.user_agent,
                "Referer": self._config.referer,
            },
        )
        try:
            response = urllib.request.urlopen(request, timeout=self._config.timeout_seconds)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ImageFetchError(f"image request failed: {type(exc).__name__}") from exc
        with response:
            stream = _open_temp_stream()
            total = 0
            try:
                while chunk := response.read(_CHUNK_SIZE):
                    total += len(chunk)
                    if total > self._config.max_bytes:
                        raise ImageFetchError("image exceeds the configured byte limit")
                    stream.write(chunk)
            except Exception:
                stream.close()
                raise
            if total == 0:
                stream.close()
                raise ImageFetchError("image response was empty")
            stream.seek(0)
            return stream


def _url_suffix(url: str) -> str:
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    _, dot, extension = name.rpartition(".")
    return f".{extension.lower()}" if dot else ""


@dataclass(frozen=True)
class GalleryDlImageResolverConfig:
    executable: str = "gallery-dl"
    total_timeout_seconds: float = 120.0
    socket_timeout_seconds: float = 30.0
    max_stdout_bytes: int = 1024 * 1024

    def __post_init__(self) -> None:
        if self.total_timeout_seconds <= 0 or self.socket_timeout_seconds <= 0:
            raise ValueError("gallery-dl resolver timeouts must be positive")
        if self.max_stdout_bytes < 1:
            raise ValueError("max_stdout_bytes must be positive")


class GalleryDlImageResolver:
    """Resolve fresh direct image URLs for one TikTok slideshow source page."""

    def __init__(self, config: GalleryDlImageResolverConfig | None = None) -> None:
        self._config = config or GalleryDlImageResolverConfig()
        self._executable = resolve_executable(self._config.executable)

    def resolve(self, url: str, limit: int) -> tuple[str, ...]:
        if limit < 1:
            return ()
        with tempfile.TemporaryDirectory(prefix="slides-resolve-") as temporary_directory:
            stdout_path = Path(temporary_directory) / "stdout.log"
            command = (
                self._executable,
                "--config-ignore",
                "--no-input",
                "--no-colors",
                "--retries",
                "0",
                "--http-timeout",
                str(self._config.socket_timeout_seconds),
                "--range",
                f"1-{limit}",
                "-o",
                "extractor.tiktok.audio=false",
                "-o",
                "extractor.tiktok.videos=false",
                "-o",
                "extractor.tiktok.covers=false",
                "-o",
                "extractor.tiktok.subtitles=false",
                "-g",
                url,
            )
            try:
                with stdout_path.open("wb") as stdout_stream:
                    process = subprocess.Popen(
                        command,
                        stdin=subprocess.DEVNULL,
                        stdout=stdout_stream,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    try:
                        process.wait(timeout=self._config.total_timeout_seconds)
                    except subprocess.TimeoutExpired:
                        self._kill_process(process)
                        raise ImageFetchError("gallery-dl image URL resolution timed out") from None
            except OSError as exc:
                raise ImageFetchError("unable to start gallery-dl executable") from exc
            if process.returncode != 0:
                raise ImageFetchError(f"gallery-dl exited with status {process.returncode}")
            return self._parse(stdout_path, limit)

    def _parse(self, path: Path, limit: int) -> tuple[str, ...]:
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise ImageFetchError("cannot read gallery-dl output") from exc
        if size > self._config.max_stdout_bytes:
            raise ImageFetchError("gallery-dl output exceeds the configured byte limit")
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ImageFetchError("cannot read gallery-dl output") from exc
        urls: list[str] = []
        seen: set[str] = set()
        for line in text.splitlines():
            candidate = line.strip()
            if not candidate or _url_suffix(candidate) not in _IMAGE_SUFFIXES:
                continue
            if candidate in seen:
                continue
            seen.add(candidate)
            urls.append(candidate)
            if len(urls) >= limit:
                break
        return tuple(urls)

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
