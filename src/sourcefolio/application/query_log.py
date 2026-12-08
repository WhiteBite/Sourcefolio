from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

QueryKind = Literal["search", "ask"]
QueryEventName = Literal["click", "open"]


class QueryLog:
    def __init__(
        self,
        path: Path,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._path = path
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def record_query(
        self,
        kind: QueryKind,
        *,
        query: str,
        filters: Mapping[str, object],
        hit_count: int,
        duration_ms: float,
        status: str | None = None,
    ) -> None:
        entry: dict[str, object] = {
            "timestamp": self._clock().isoformat(),
            "entry": "query",
            "kind": kind,
            "query": query,
            "filters": dict(filters),
            "hit_count": hit_count,
            "duration_ms": round(duration_ms, 3),
        }
        if status is not None:
            entry["status"] = status
        self._append(entry)

    def record_event(
        self,
        event: QueryEventName,
        *,
        query: str | None = None,
        source_id: str | None = None,
        capture_id: str | None = None,
        rank: int | None = None,
    ) -> None:
        entry: dict[str, object] = {
            "timestamp": self._clock().isoformat(),
            "entry": "event",
            "kind": event,
        }
        if query is not None:
            entry["query"] = query
        if source_id is not None:
            entry["source_id"] = source_id
        if capture_id is not None:
            entry["capture_id"] = capture_id
        if rank is not None:
            entry["rank"] = rank
        self._append(entry)

    def read_entries(self) -> tuple[dict[str, object], ...]:
        if not self._path.exists():
            return ()
        entries: list[dict[str, object]] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            parsed: object = json.loads(line)
            if isinstance(parsed, dict):
                entries.append({str(key): value for key, value in parsed.items()})
        return tuple(entries)

    def _append(self, entry: Mapping[str, object]) -> None:
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n"
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as stream:
                stream.write(line)
