from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sourcefolio.application.query_log import QueryLog

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


def test_query_log_appends_query_and_event_entries(tmp_path: Path) -> None:
    path = tmp_path / "control" / "query-log.jsonl"
    log = QueryLog(path, clock=lambda: NOW)

    log.record_query(
        "search",
        query="needle",
        filters={"limit": 10, "collection": "Нейронки"},
        hit_count=2,
        duration_ms=3.4567,
    )
    log.record_query(
        "ask",
        query="what is needle",
        filters={"limit": 10},
        hit_count=1,
        duration_ms=8,
        status="retrieval_only",
    )
    log.record_event(
        "click",
        query="needle",
        source_id="src_" + "1" * 64,
        capture_id="cap_" + "2" * 64,
        rank=1,
    )

    entries = log.read_entries()
    assert len(entries) == 3
    assert entries[0] == {
        "timestamp": NOW.isoformat(),
        "entry": "query",
        "kind": "search",
        "query": "needle",
        "filters": {"limit": 10, "collection": "Нейронки"},
        "hit_count": 2,
        "duration_ms": 3.457,
    }
    assert entries[1]["kind"] == "ask"
    assert entries[1]["status"] == "retrieval_only"
    assert entries[2] == {
        "timestamp": NOW.isoformat(),
        "entry": "event",
        "kind": "click",
        "query": "needle",
        "source_id": "src_" + "1" * 64,
        "capture_id": "cap_" + "2" * 64,
        "rank": 1,
    }


def test_query_log_reads_empty_missing_file(tmp_path: Path) -> None:
    assert QueryLog(tmp_path / "missing.jsonl").read_entries() == ()
