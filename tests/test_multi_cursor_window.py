"""What a window does with declared cursors, between the output and the drawing."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest

from flower_cursor import observer
from flower_cursor.cursor_shape import EDGE, MIDDLE
from flower_cursor.lifecycle import CursorCell
from flower_cursor.multi_cursor import CLEAR_ALL


class _Drawing:
  def __init__(self) -> None:
    self.frames: list[tuple[CursorCell | None, tuple[CursorCell, ...]]] = []
    self.moved: tuple[CursorCell | None, float] = (None, EDGE)
    self.anchors: list[tuple[float, tuple[float, ...]]] = []

  def move_to(self, cell: CursorCell, anchor: float) -> None:
    self.moved = (cell, anchor)

  def screen_reset(self, sequence: bytes) -> None: ...

  def tick(self, duration, cell, window_size, visible, cells, anchors) -> None:
    self.frames.append((cell, cells))
    self.anchors.append((self.moved[1], anchors))


@pytest.fixture
def window(monkeypatch):
  output = io.BytesIO()
  monkeypatch.setattr(observer.sys, "stdout", SimpleNamespace(buffer=output))
  monkeypatch.setattr(observer, "connect", lambda *_, **__: None)
  monkeypatch.setattr(observer, "_grow", lambda *_: _Drawing())
  monkeypatch.setattr(observer._Window, "_window_size", lambda self: (24, 80, 800, 480))
  target = observer._Window(SimpleNamespace(poll_interval=1, fps=60), recipe=None, command=[], log_file=None)
  target.tracker.screen_size = (24, 80)
  return target


def child_writes(window, data: bytes) -> bool:
  window.output_arbiter.feed_child(data)
  return window.on_output(data)


def marks(*rows: int) -> bytes:
  return b"\x1b[>29" + b"".join(b";2:%d:1" % (row + 1) for row in rows) + b" q"


def column(*rows: int) -> tuple[CursorCell, ...]:
  return tuple(CursorCell(row, 0) for row in rows)


def test_kittys_own_cursors_are_cleared_in_the_write_that_places_them(window) -> None:
  child_writes(window, b"text" + marks(1, 2) + b"more")
  assert window.output.getvalue() == b"text" + marks(1, 2) + CLEAR_ALL + b"more"
  window.on_tick(1 / 60)
  assert window.output.getvalue().count(CLEAR_ALL) == 1


def test_a_new_set_of_cursors_waits_for_the_caret_that_goes_with_it(window) -> None:
  assert child_writes(window, marks(1, 2, 3))
  window.on_cursor(CursorCell(3, 0))
  window.on_tick(1 / 60)
  assert window.drawing.frames[-1] == (CursorCell(3, 0), column(1, 2, 3))

  # Everything moves down a line: the caret still held is now the middle mark.
  assert child_writes(window, CLEAR_ALL + marks(2, 3, 4))
  window.on_tick(1 / 60)
  assert window.drawing.frames[-1] == (CursorCell(3, 0), column(1, 2, 3))
  window.on_cursor(CursorCell(4, 0))
  window.on_tick(1 / 60)
  assert window.drawing.frames[-1] == (CursorCell(4, 0), column(2, 3, 4))


def test_declaring_the_same_cursors_again_makes_no_report_stale(window) -> None:
  assert child_writes(window, marks(1, 2))
  assert not child_writes(window, CLEAR_ALL + marks(1, 2))
  assert not child_writes(window, b"typing")


def test_the_flower_stands_where_the_programs_cursor_shape_points(window) -> None:
  window.on_cursor(CursorCell(3, 5))
  window.on_tick(1 / 60)
  assert window.drawing.anchors[-1] == (EDGE, ())
  # A new shape alone is worth asking where the caret is: it may have moved too.
  assert child_writes(window, b"\x1b[2 q")
  window.on_cursor(CursorCell(3, 5))
  window.on_tick(1 / 60)
  assert window.drawing.anchors[-1] == (MIDDLE, ())
  assert not child_writes(window, b"\x1b[2 q")


def test_a_new_shape_waits_for_the_caret_that_goes_with_it(window) -> None:
  child_writes(window, b"\x1b[6 q")
  window.on_cursor(CursorCell(3, 5))
  # Leaving insert mode: a block, one cell to the left.
  assert child_writes(window, b"\x1b[2 q\x1b[4;5H")
  window.on_tick(1 / 60)
  assert (window.drawing.frames[-1][0], window.drawing.anchors[-1][0]) == (CursorCell(3, 5), EDGE)
  window.on_cursor(CursorCell(3, 4))
  window.on_tick(1 / 60)
  assert (window.drawing.frames[-1][0], window.drawing.anchors[-1][0]) == (CursorCell(3, 4), MIDDLE)


def test_marks_that_follow_the_main_cursor_take_its_shape_and_others_keep_their_own(window) -> None:
  child_writes(window, b"\x1b[2 q" + marks(1) + b"\x1b[>2;2:3:1 q" + b"\x1b[>1;2:4:1 q")
  window.on_cursor(CursorCell(1, 0))
  window.on_tick(1 / 60)
  assert window.drawing.frames[-1][1] == column(1, 2, 3)
  assert window.drawing.anchors[-1] == (MIDDLE, (MIDDLE, EDGE, MIDDLE))
  child_writes(window, b"\x1b[6 q")
  window.on_cursor(CursorCell(1, 0))
  window.on_tick(1 / 60)
  assert window.drawing.anchors[-1] == (EDGE, (EDGE, EDGE, MIDDLE))
