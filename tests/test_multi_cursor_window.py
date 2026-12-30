"""What a window does with declared cursors, between the output and the drawing."""

from __future__ import annotations

import select
import socket
import time
from types import SimpleNamespace

import pytest

from flower_cursor import observer, wire
from flower_cursor.cursor_shape import EDGE, MIDDLE
from flower_cursor.cursor_visibility import CURSOR_HIDE
from flower_cursor.lifecycle import CursorCell
from flower_cursor.multi_cursor import CLEAR_ALL


class Window(observer._Window):
  """A window with the renderer's end of its connection in the test's hands."""

  def __init__(self) -> None:
    super().__init__(SimpleNamespace(poll_interval=1, fps=60), recipe=None, log_file=None)
    ours, self.renderer = socket.socketpair()
    hello = {"first": 1000, "last": 9000, "anchors": [1000, 1999]}
    self.link._connector = lambda *_, **__: (ours, hello)
    self.start()
    self._serve()

  def _window_size(self):
    self.tracker.screen_size = (24, 80)
    return 24, 80, 800, 480

  def _serve(self) -> None:
    readable, _, _ = select.select(self.link.interest()[0], [], [], 5)
    assert readable
    self.service(readable, [])
    self.settle()

  def written(self) -> bytes:
    output = bytes(self.outgoing._data)
    self.outgoing.clear()
    return output

  def child_writes(self, data: bytes) -> bool:
    """Whether what the child wrote makes the answers in flight stale."""
    before = self._declaration
    self.output_arbiter.feed_child(data)
    self.on_output(data)
    self.settle()
    return self._declaration != before

  def answer(self, cell: CursorCell) -> None:
    self.on_cursor(cell, self.before_query()[1])

  def frame(self) -> dict:
    """What the renderer is asked for, once it has answered."""
    self.on_tick(1 / 60)
    header, _ = wire.receive(self.renderer)
    wire.send(self.renderer, {"wants": True, "shown": True})
    self._serve()
    for event, *details in header["ev"]:
      if event == "move":
        self.moved = details
    header["cells"] = tuple(CursorCell(*cell) for cell in header["cells"])
    header["cell"] = header["cell"] and CursorCell(*header["cell"])
    return header


@pytest.fixture
def window():
  target = Window()
  yield target
  target.link.close()
  target.renderer.close()


def marks(*rows: int) -> bytes:
  return b"\x1b[>29" + b"".join(b";2:%d:1" % (row + 1) for row in rows) + b" q"


def column(*rows: int) -> tuple[CursorCell, ...]:
  return tuple(CursorCell(row, 0) for row in rows)


def test_kitty_keeps_its_cursors_until_there_are_flowers_for_them(window) -> None:
  window.child_writes(b"text" + marks(1, 2))
  assert window.written() == b"text" + marks(1, 2)
  window.frame()
  assert window.written() == CURSOR_HIDE + CLEAR_ALL


def test_kittys_own_cursors_are_cleared_in_the_write_that_places_them(window) -> None:
  window.frame()
  window.written()
  window.child_writes(b"text" + marks(1, 2) + b"more")
  assert window.written() == b"text" + marks(1, 2) + CLEAR_ALL + b"more"
  window.frame()
  assert CLEAR_ALL not in window.written()


def test_a_lost_renderer_gives_kitty_every_cursor_back(window) -> None:
  window.frame()
  window.child_writes(marks(1, 2))
  window.written()
  window.link.drop()
  window.settle()
  output = window.written()
  assert b"\x1b[?25h" in output
  assert b"2:2:1" in output and b"2:3:1" in output


def test_a_new_set_of_cursors_waits_for_the_caret_that_goes_with_it(window) -> None:
  assert window.child_writes(marks(1, 2, 3))
  window.answer(CursorCell(3, 0))
  frame = window.frame()
  assert (frame["cell"], frame["cells"]) == (CursorCell(3, 0), column(1, 2, 3))

  # Everything moves down a line: the caret still held is now the middle mark.
  _, asked_before = window.before_query()
  assert window.child_writes(CLEAR_ALL + marks(2, 3, 4))
  window.on_cursor(CursorCell(3, 0), asked_before)
  frame = window.frame()
  assert (frame["cell"], frame["cells"]) == (CursorCell(3, 0), column(1, 2, 3))
  window.answer(CursorCell(4, 0))
  frame = window.frame()
  assert (frame["cell"], frame["cells"]) == (CursorCell(4, 0), column(2, 3, 4))


def test_declaring_the_same_cursors_again_makes_no_report_stale(window) -> None:
  assert window.child_writes(marks(1, 2))
  assert not window.child_writes(CLEAR_ALL + marks(1, 2))
  assert not window.child_writes(b"typing")


def test_the_flower_stands_where_the_programs_cursor_shape_points(window) -> None:
  window.answer(CursorCell(3, 5))
  window.frame()
  assert window.moved[:3] == [3, 5, EDGE]
  # A new shape alone is worth asking where the caret is: it may have moved too.
  assert window.child_writes(b"\x1b[2 q")
  window.answer(CursorCell(3, 5))
  window.frame()
  assert window.moved[:3] == [3, 5, MIDDLE]
  assert not window.child_writes(b"\x1b[2 q")


def test_a_new_shape_waits_for_the_caret_that_goes_with_it(window) -> None:
  window.child_writes(b"\x1b[6 q")
  window.answer(CursorCell(3, 5))
  # Leaving insert mode: a block, one cell to the left.
  _, asked_before = window.before_query()
  assert window.child_writes(b"\x1b[2 q\x1b[4;5H")
  window.on_cursor(CursorCell(3, 5), asked_before)
  window.frame()
  assert window.moved[:3] == [3, 5, EDGE]
  window.answer(CursorCell(3, 4))
  window.frame()
  assert window.moved[:3] == [3, 4, MIDDLE]


def test_marks_that_follow_the_main_cursor_take_its_shape_and_others_keep_their_own(window) -> None:
  window.child_writes(b"\x1b[2 q" + marks(1) + b"\x1b[>2;2:3:1 q" + b"\x1b[>1;2:4:1 q")
  window.answer(CursorCell(1, 0))
  frame = window.frame()
  assert frame["cells"] == column(1, 2, 3)
  assert (window.moved[2], frame["anchors"]) == (MIDDLE, [MIDDLE, EDGE, MIDDLE])
  window.child_writes(b"\x1b[6 q")
  window.answer(CursorCell(1, 0))
  frame = window.frame()
  assert (window.moved[2], frame["anchors"]) == (EDGE, [EDGE, EDGE, MIDDLE])


def test_an_answer_from_before_the_screen_was_wiped_is_not_used(window) -> None:
  _, asked_before = window.before_query()
  window.child_writes(b"\x1b[?1049h")
  window.on_cursor(CursorCell(3, 5), asked_before)
  assert window.current_cell is None


def test_a_scroll_is_counted_and_a_line_down_is_not(window) -> None:
  def scrolls(data: bytes, cell: CursorCell) -> int:
    window.child_writes(data)
    window.answer(cell)
    window.frame()
    return window.moved[5]

  start = scrolls(b"", CursorCell(5, 0))
  # What nvim sends for `j` and `k`, and any program for a line in mid-screen.
  assert scrolls(b"\n", CursorCell(6, 0)) == start
  assert scrolls(b"\x1bM", CursorCell(5, 0)) == start
  assert scrolls(b"\x1b[24;1H", CursorCell(23, 0)) == start
  # Output that ends with the prompt where it was before, at the bottom.
  assert scrolls(b"\r\nout\r\n$ ", CursorCell(23, 2)) == start + 1
  assert scrolls(b"\x1b[3S", CursorCell(23, 2)) == start + 2
  assert scrolls(b"\x1b[H", CursorCell(0, 0)) == start + 2
  assert scrolls(b"\x1bM", CursorCell(0, 0)) == start + 3


def test_a_filled_last_column_is_told_from_the_line_below(window) -> None:
  # Kitty says the start of the next line; the anchor went one past the end.
  window.answer(CursorCell(3, 78))
  window.child_writes(b"ab")
  window.answer(CursorCell(4, 0))
  window.frame()
  assert window.moved[:2] == [3, 79] and window.moved[4] == 1
  # Moving there is another matter.
  window.child_writes(b"\x1b[5;1H")
  window.answer(CursorCell(4, 0))
  window.frame()
  assert window.moved[:2] == [4, 0] and window.moved[4] == 0


def _hide_the_caret(window) -> None:
  window.child_writes(b"\x1b[?25l")
  assert window.native_cursor.poll(time.monotonic() + 1)
  window._caret_ownership_changed()


def test_a_hidden_caret_leaves_the_other_cursors_their_flowers(window) -> None:
  window.child_writes(marks(1, 2))
  window.answer(CursorCell(5, 0))
  window.frame()
  _hide_the_caret(window)
  # What they hang on is still planted at the caret, wherever it wanders.
  assert window.wants_cursor()
  window.answer(CursorCell(9, 4))
  frame = window.frame()
  assert [event[0] for event in frame["ev"]] == ["caret_gone", "anchor"]
  assert frame["ev"][1][1:3] == [9, 4]
  assert (frame["drawing"], frame["caret"], frame["cells"]) == (True, False, column(1, 2))

  # A new set is taken in, and so is the end of it; then there is nothing to ask.
  window.child_writes(CLEAR_ALL + marks(3))
  window.answer(CursorCell(9, 4))
  assert window.frame()["cells"] == column(3)
  window.child_writes(CLEAR_ALL)
  assert window.wants_cursor()
  window.answer(CursorCell(9, 4))
  assert window.frame()["cells"] == ()
  assert not window.wants_cursor()

  window.child_writes(b"\x1b[?25h")
  window.answer(CursorCell(9, 4))
  frame = window.frame()
  assert frame["caret"] and frame["ev"][-1][0] == "move"


def test_cursors_declared_under_a_hidden_caret_get_flowers_too(window) -> None:
  _hide_the_caret(window)
  assert not window.wants_cursor()
  window.child_writes(marks(1, 2))
  assert window.wants_cursor()
  window.answer(CursorCell(9, 4))
  assert window.frame()["cells"] == column(1, 2)


def test_nothing_is_drawn_for_a_window_in_the_background_with_its_caret_hidden(window) -> None:
  window.child_writes(marks(1, 2))
  window.answer(CursorCell(5, 0))
  _hide_the_caret(window)
  window.on_focus(False)
  frame = window.frame()
  assert frame["ev"][-1] == ["wither"] and not frame["drawing"] and frame["cells"] == ()
