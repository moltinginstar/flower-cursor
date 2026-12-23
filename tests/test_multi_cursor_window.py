"""What a window does with declared cursors, between the output and the drawing."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest

from flower_cursor import observer
from flower_cursor.lifecycle import CursorCell
from flower_cursor.multi_cursor import CLEAR_ALL


class _Drawing:
  def __init__(self) -> None:
    self.frames: list[tuple[CursorCell | None, tuple[CursorCell, ...]]] = []

  def move_to(self, cell: CursorCell) -> None: ...

  def screen_reset(self, sequence: bytes) -> None: ...

  def tick(self, duration, cell, window_size, visible, cells) -> None:
    self.frames.append((cell, cells))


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
