from __future__ import annotations

import hashlib
import json
from pathlib import Path

from sourcefolio.adapters.filesystem.atomic import write_immutable_bytes
from sourcefolio.application.item_note import ItemNote
from sourcefolio.domain.source import CaptureId


class FileSystemItemNoteStore:
    NAMESPACE = "item-notes"

    def __init__(self, derived_root: Path) -> None:
        self._root = derived_root / self.NAMESPACE

    def save(self, note: ItemNote) -> None:
        body = json.dumps(note.to_payload(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        data = body.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()[:16]
        path = self._root / note.source_id / f"{note.capture_id}__{digest}.json"
        write_immutable_bytes(path, data)

    def for_capture(self, capture_id: CaptureId) -> ItemNote | None:
        candidates = sorted(self._paths(capture_id), key=_mtime, reverse=True)
        for path in candidates:
            note = _read(path)
            if note is not None:
                return note
        return None

    def iter_all(self) -> tuple[ItemNote, ...]:
        newest: dict[str, tuple[float, ItemNote]] = {}
        for path in self._root.glob("*/*.json"):
            note = _read(path)
            if note is None:
                continue
            stamp = _mtime(path)
            current = newest.get(note.capture_id)
            if current is None or stamp > current[0]:
                newest[note.capture_id] = (stamp, note)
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


def _read(path: Path) -> ItemNote | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return ItemNote.from_payload(payload)
    except (KeyError, ValueError, TypeError):
        return None
