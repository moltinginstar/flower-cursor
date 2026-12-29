"""The flower stands where the cursor shape a program picked would point."""

from __future__ import annotations

from pathlib import Path

import pytest

from flower_cursor.cursor_shape import BEAM, BLOCK, EDGE, MIDDLE, UNDERLINE, UNSET, CursorShapeTracker
from flower_cursor.geometry import FlowerLayout, ViewportGeometry
from flower_cursor.layered import LayeredRuntime
from flower_cursor.lifecycle import CursorCell
from flower_cursor.vt_framer import VTFramer

MANIFEST = Path("src/flower_cursor/assets/anemone/manifest.json")


def after(data: bytes) -> CursorShapeTracker:
  tracker = CursorShapeTracker()
  VTFramer().feed(data, tracker.handle)
  return tracker


@pytest.mark.parametrize(
  ("style", "shape", "anchor"),
  [
    (b"", UNSET, EDGE),
    (b"0", UNSET, EDGE),
    (b"1", BLOCK, MIDDLE),
    (b"2", BLOCK, MIDDLE),
    (b"3", UNDERLINE, MIDDLE),
    (b"4", UNDERLINE, MIDDLE),
    (b"5", BEAM, EDGE),
    (b"6", BEAM, EDGE),
    (b"7", UNSET, EDGE),
  ],
)
def test_each_style_is_a_shape_and_each_shape_a_place_in_the_cell(style: bytes, shape: int, anchor: float) -> None:
  tracker = after(b"\x1b[2 q\x1b[" + style + b" q")
  assert (tracker.shape, tracker.anchor) == (shape, anchor)


def test_a_program_that_picks_no_shape_gets_the_edge() -> None:
  assert after(b"plain text\x1b[2J").anchor == EDGE


@pytest.mark.parametrize("reset", [b"\x1bc", b"\x1b[!p"])
def test_a_terminal_reset_unsets_the_shape(reset: bytes) -> None:
  assert after(b"\x1b[2 q" + reset).shape == UNSET


def test_clearing_the_screen_keeps_the_shape() -> None:
  assert after(b"\x1b[2 q\x1b[2J").shape == BLOCK


def test_the_alternate_screen_starts_unset_and_1049_gives_the_shape_back() -> None:
  assert after(b"\x1b[6 q\x1b[?1049h").shape == UNSET
  assert after(b"\x1b[6 q\x1b[?1049h\x1b[2 q\x1b[?1049l").shape == BEAM
  # Neither older mode saves the cursor, so leaving keeps the last shape.
  assert after(b"\x1b[6 q\x1b[?1047h\x1b[2 q\x1b[?1047l").shape == BLOCK


def grown() -> LayeredRuntime:
  runtime = LayeredRuntime(MANIFEST)
  runtime.set_geometry(ViewportGeometry(24, 80, 1280, 792), FlowerLayout(runtime.pose_library.root_anchor))
  runtime.move_to(CursorCell(5, 10))
  for _ in range(60):
    runtime.update(1 / 60)
  return runtime


def test_a_new_shape_moves_the_flower_across_its_cell_without_regrowing_it() -> None:
  runtime = grown()
  (before,) = runtime.visuals()
  runtime.cell_anchor = MIDDLE
  runtime.update(0)
  (moved,) = runtime.visuals()
  assert (before.cell_anchor, moved.cell_anchor) == (EDGE, MIDDLE)
  assert (moved.identifier, moved.pose) == (before.identifier, before.pose)


def test_a_flower_left_behind_keeps_its_place_when_the_shape_changes() -> None:
  runtime = grown()
  runtime.move_to(CursorCell(5, 9))
  runtime.cell_anchor = MIDDLE
  runtime.update(1 / 60)
  assert {visual.cell.column: visual.cell_anchor for visual in runtime.visuals()} == {10: EDGE, 9: MIDDLE}
