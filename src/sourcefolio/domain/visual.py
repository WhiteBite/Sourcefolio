from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from pydantic import Field, JsonValue, model_validator

from sourcefolio.domain.common import (
    ContractModel,
    NonEmptyStr,
    UtcDateTime,
    content_id,
)
from sourcefolio.domain.source import ArtifactId, CaptureId, SourceId


class VisualNoteContent(ContractModel):
    """The reading itself; the content id lives on VisualNote."""

    schema_version: Literal["visual-note/v1"] = "visual-note/v1"
    source_id: SourceId
    capture_id: CaptureId
    artifact_id: ArtifactId
    frame_seconds: float
    slide: int | None = Field(default=None, ge=1)
    model: NonEmptyStr
    prompt_fingerprint: str
    created_at: UtcDateTime
    summary: str
    layout: str = ""
    components: tuple[str, ...] = ()
    palette: tuple[str, ...] = ()
    typography: str = ""
    interactions: tuple[str, ...] = ()
    reusable: tuple[str, ...] = ()
    text_quotes: tuple[str, ...] = ()
    grounded: bool = True
    limitations: tuple[NonEmptyStr, ...] = ()


class VisualNote(VisualNoteContent):
    """A design reading of one video frame; text claims are grounded separately."""

    visual_note_id: str

    @model_validator(mode="after")
    def id_matches_content(self) -> VisualNote:
        expected = content_id("vn", self.model_dump(mode="json", exclude={"visual_note_id"}))
        if self.visual_note_id != expected:
            raise ValueError("visual_note_id does not match visual note content")
        return self

    @classmethod
    def create(
        cls,
        *,
        source_id: SourceId,
        capture_id: CaptureId,
        artifact_id: ArtifactId,
        frame_seconds: float,
        slide: int | None = None,
        model: str,
        prompt_fingerprint: str,
        created_at: UtcDateTime,
        summary: str,
        layout: str = "",
        components: tuple[str, ...] = (),
        palette: tuple[str, ...] = (),
        typography: str = "",
        interactions: tuple[str, ...] = (),
        reusable: tuple[str, ...] = (),
        text_quotes: tuple[str, ...] = (),
        grounded: bool = True,
        limitations: tuple[str, ...] = (),
    ) -> VisualNote:
        content = VisualNoteContent(
            source_id=source_id,
            capture_id=capture_id,
            artifact_id=artifact_id,
            frame_seconds=frame_seconds,
            slide=slide,
            model=model,
            prompt_fingerprint=prompt_fingerprint,
            created_at=created_at,
            summary=summary,
            layout=layout,
            components=components,
            palette=palette,
            typography=typography,
            interactions=interactions,
            reusable=reusable,
            text_quotes=text_quotes,
            grounded=grounded,
            limitations=limitations,
        )
        payload = content.model_dump(mode="json")
        return cls(visual_note_id=content_id("vn", payload), **payload)

    def to_payload(self) -> dict[str, JsonValue]:
        return {
            "schema_version": self.schema_version,
            "visual_note_id": self.visual_note_id,
            "source_id": self.source_id,
            "capture_id": self.capture_id,
            "artifact_id": self.artifact_id,
            "frame_seconds": self.frame_seconds,
            "slide": self.slide,
            "model": self.model,
            "prompt_fingerprint": self.prompt_fingerprint,
            "created_at": self.created_at.isoformat(),
            "summary": self.summary,
            "layout": self.layout,
            "components": list(self.components),
            "palette": list(self.palette),
            "typography": self.typography,
            "interactions": list(self.interactions),
            "reusable": list(self.reusable),
            "text_quotes": list(self.text_quotes),
            "grounded": self.grounded,
            "limitations": list(self.limitations),
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, JsonValue]) -> VisualNote:
        created_at = payload.get("created_at")
        if not isinstance(created_at, str):
            raise ValueError("visual note has no created_at")
        return cls(
            visual_note_id=_as_str(payload.get("visual_note_id")),
            source_id=_as_str(payload.get("source_id")),
            capture_id=_as_str(payload.get("capture_id")),
            artifact_id=_as_str(payload.get("artifact_id")),
            frame_seconds=_as_float(payload.get("frame_seconds")),
            slide=_as_slide(payload.get("slide")),
            model=_as_str(payload.get("model")),
            prompt_fingerprint=_as_str(payload.get("prompt_fingerprint")),
            created_at=created_at,
            summary=_as_str(payload.get("summary")),
            layout=_as_str(payload.get("layout")),
            components=_as_tuple(payload.get("components")),
            palette=_as_tuple(payload.get("palette")),
            typography=_as_str(payload.get("typography")),
            interactions=_as_tuple(payload.get("interactions")),
            reusable=_as_tuple(payload.get("reusable")),
            text_quotes=_as_tuple(payload.get("text_quotes")),
            grounded=payload.get("grounded") is not False,
            limitations=_as_tuple(payload.get("limitations")),
        )


def _as_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _as_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("visual note has no frame_seconds")
    return float(value)


def _as_slide(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 1 else None


def _as_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())
