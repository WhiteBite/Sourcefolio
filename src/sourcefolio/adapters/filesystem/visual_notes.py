from __future__ import annotations

import hashlib
import json
from pathlib import Path

from sourcefolio.adapters.filesystem.atomic import write_immutable_bytes
from sourcefolio.domain.source import CaptureId
from sourcefolio.domain.visual import VisualNote


class FileSystemVisualNoteStore:
    NAMESPACE = "visual-notes"

    def __init__(self, derived_root: Path) -> None:
        self._root = derived_root / self.NAMESPACE

    def save(self, note: VisualNote) -> None:
        body = json.dumps(note.to_payload(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        data = body.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()[:16]
        frame = f"{note.frame_seconds:07.1f}"
        path = self._root / note.source_id / f"{note.capture_id}__{frame}__{digest}.json"
        write_immutable_bytes(path, data)

    def for_frame(self, capture_id: CaptureId, frame_seconds: float) -> VisualNote | None:
        for path in sorted(self._paths(capture_id), key=_mtime, reverse=True):
            note = _read(path)
            if note is not None and abs(note.frame_seconds - frame_seconds) < 0.05:
                return note
        return None

    def for_capture(self, capture_id: CaptureId) -> tuple[VisualNote, ...]:
        newest: dict[int, tuple[float, VisualNote]] = {}
        for path in self._paths(capture_id):
            note = _read(path)
            if note is None:
                continue
            key = round(note.frame_seconds * 10)
            stamp = _mtime(path)
            current = newest.get(key)
            if current is None or stamp > current[0]:
                newest[key] = (stamp, note)
        return tuple(
            note for _, note in sorted(newest.values(), key=lambda item: item[1].frame_seconds)
        )

    def iter_all(self) -> tuple[VisualNote, ...]:
        newest: dict[tuple[str, int], tuple[float, VisualNote]] = {}
        if not self._root.is_dir():
            return ()
        for path in self._root.glob("*/*.json"):
            note = _read(path)
            if note is None:
                continue
            key = (note.capture_id, round(note.frame_seconds * 10))
            stamp = _mtime(path)
            current = newest.get(key)
            if current is None or stamp > current[0]:
                newest[key] = (stamp, note)
        return tuple(
            note for _, note in sorted(newest.values(), key=lambda item: item[1].source_id)
        )

    def _paths(self, capture_id: CaptureId) -> list[Path]:
        if not self._root.is_dir():
            return []
        return list(self._root.glob(f"*/{capture_id}__*.json"))


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _read(path: Path) -> VisualNote | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return VisualNote.from_payload(payload)
    except (KeyError, ValueError, TypeError):
        return None
