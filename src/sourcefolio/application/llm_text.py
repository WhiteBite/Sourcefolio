from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from sourcefolio.application.extraction_ports import ExtractionRepository
from sourcefolio.application.saved_index import saved_comments, saved_index, saved_str
from sourcefolio.domain.source import CaptureId, SourcePacket

_MAX_COMMENTS = 10


def _balanced_object(text: str, start: int) -> str | None:
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        character = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def extract_json_object(text: str) -> dict[str, Any]:
    for start, character in enumerate(text):
        if character != "{":
            continue
        candidate = _balanced_object(text, start)
        if candidate is None:
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("no JSON object found in LLM response")


def build_source_prompt(packet: SourcePacket) -> str:
    return item_prompt(packet)


def item_prompt(
    packet: SourcePacket,
    ocr_text: str = "",
    note_text: str = "",
    extra_block: str = "",
) -> str:
    saved = saved_index(packet)
    lines = [
        f"URL: {packet.source.canonical_url or 'unknown'}",
        f"Author: {saved_str(saved, 'author') or 'unknown'}",
        f"Description: {saved_str(saved, 'desc') or ''}",
    ]
    if note_text:
        lines.append("Structured note (agent inference from the same item):")
        lines.append(note_text)
    comments = saved_comments(saved)
    if comments:
        lines.append("Comments:")
        for comment in comments[:_MAX_COMMENTS]:
            text = saved_str(comment, "text")
            if text:
                lines.append(f"- {text}")
    if ocr_text:
        lines.append("OCR:")
        lines.append(ocr_text)
    if extra_block:
        lines.append(extra_block)
    return "\n".join(lines)


def truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def ocr_prompt_text(
    extractions: ExtractionRepository | None,
    capture_id: CaptureId,
    max_ocr_kb: int,
) -> str:
    if extractions is None:
        return ""
    parts: list[str] = []
    for record in extractions.iter_for_capture(capture_id):
        text = record.text.strip()
        if text:
            parts.append(text)
    return truncate_utf8("\n".join(parts), max_ocr_kb * 1024)


BATCH_PROMPT_SUFFIX = (
    " You are given several items separated by '=== ITEM <id> ===' markers. "
    "Return ONLY one JSON array with exactly one object per item, in the same order, "
    'and each object must carry "id" copied verbatim from its marker. '
    "Judge every item only from the text under its own marker."
)


def batch_marker(identifier: str) -> str:
    return f"=== ITEM {identifier} ==="


def extract_json_objects_by_id(text: str, identifiers: Iterable[str]) -> dict[str, dict[str, Any]]:
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end <= start:
        return {}
    try:
        parsed = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, list):
        return {}
    wanted = set(identifiers)
    objects: dict[str, dict[str, Any]] = {}
    for item in parsed:
        if not isinstance(item, dict):
            continue
        identifier = item.get("id")
        if isinstance(identifier, str) and identifier in wanted and identifier not in objects:
            objects[identifier] = item
    return objects
