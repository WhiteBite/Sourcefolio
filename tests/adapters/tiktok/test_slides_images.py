from __future__ import annotations

from pathlib import Path

import pytest

from conftest import write_fake_executable
from sourcefolio.adapters.tiktok.slides_images import (
    GalleryDlImageResolver,
    GalleryDlImageResolverConfig,
    ImageFetchError,
)


def resolver(path: Path, body: str, **changes: object) -> GalleryDlImageResolver:
    executable = write_fake_executable(path / "fake-gallery-dl", body)
    config = GalleryDlImageResolverConfig(
        executable=str(executable),
        total_timeout_seconds=5,
        **changes,
    )
    return GalleryDlImageResolver(config)


def test_resolver_returns_only_image_urls_in_order(tmp_path: Path) -> None:
    body = """
import sys
sys.stdout.write("https://cdn.example/1.jpeg\\n")
sys.stdout.write("https://cdn.example/audio.m4a\\n")
sys.stdout.write("https://cdn.example/2.webp\\n")
sys.stdout.write("https://cdn.example/1.jpeg\\n")
"""
    result = resolver(tmp_path, body).resolve("https://www.tiktok.com/@x/photo/1", 5)

    assert result == ("https://cdn.example/1.jpeg", "https://cdn.example/2.webp")


def test_resolver_raises_on_nonzero_exit(tmp_path: Path) -> None:
    body = "raise SystemExit(1)\n"

    with pytest.raises(ImageFetchError):
        resolver(tmp_path, body).resolve("https://www.tiktok.com/@x/photo/1", 5)


def test_resolver_raises_on_oversized_stdout(tmp_path: Path) -> None:
    body = 'print("x" * 5000)\n'

    with pytest.raises(ImageFetchError):
        resolver(tmp_path, body, max_stdout_bytes=100).resolve(
            "https://www.tiktok.com/@x/photo/1",
            5,
        )


def test_resolver_config_rejects_non_positive_values() -> None:
    with pytest.raises(ValueError):
        GalleryDlImageResolverConfig(total_timeout_seconds=0)
    with pytest.raises(ValueError):
        GalleryDlImageResolverConfig(socket_timeout_seconds=0)
    with pytest.raises(ValueError):
        GalleryDlImageResolverConfig(max_stdout_bytes=0)
