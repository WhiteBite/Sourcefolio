from __future__ import annotations

from sourcefolio.application.projection_types import GeneratedDocument
from sourcefolio.application.ui_serve import _Context


class _Projection:
    def __init__(self) -> None:
        self.calls = 0

    def render(self, packets: object = None) -> GeneratedDocument:
        self.calls += 1
        return GeneratedDocument(path="index.html", content="ok")


def _context(projection: _Projection, stamp: list[int]) -> _Context:
    return _Context(
        projection=projection,
        artifacts=object(),
        notes=object(),
        packets={},
        stamp=lambda: stamp[0],
    )


def test_document_is_rendered_once_until_stamp_changes() -> None:
    projection = _Projection()
    stamp = [1]
    context = _context(projection, stamp)

    first = context.document()
    second = context.document()

    assert first == b"ok"
    assert first is second
    assert projection.calls == 1

    stamp[0] = 2

    assert context.document() == b"ok"
    assert projection.calls == 2
