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


def test_a_new_shape_in_the_same_cell_withers_one_flower_and_grows_the_next() -> None:
  runtime = grown()
  (edge,) = runtime.visuals()
  runtime.move_to(CursorCell(5, 10), MIDDLE)
  runtime.update(1 / 60)
  leaving, sprouting = runtime.visuals()
  assert (leaving.identifier, leaving.cell_anchor) == (edge.identifier, EDGE)
  assert (sprouting.cell, sprouting.cell_anchor) == (edge.cell, MIDDLE)
  assert leaving.pose.vitality < edge.pose.vitality
  assert sprouting.pose.stem < edge.pose.stem
  for _ in range(240):
    runtime.move_to(CursorCell(5, 10), MIDDLE)
    runtime.update(1 / 60)
  (left,) = runtime.visuals()
  assert (left.identifier, left.cell_anchor) == (sprouting.identifier, MIDDLE)


def test_going_straight_back_to_a_shape_revives_the_flower_it_had() -> None:
  runtime = grown()
  (edge,) = runtime.visuals()
  runtime.move_to(CursorCell(5, 10), MIDDLE)
  runtime.update(1 / 60)
  runtime.move_to(CursorCell(5, 10), EDGE)
  assert runtime.active is not None
  assert runtime.active.flower.identifier == edge.identifier


def test_a_flower_left_behind_keeps_its_place_when_the_shape_changes() -> None:
  runtime = grown()
  runtime.move_to(CursorCell(5, 9), MIDDLE)
  runtime.update(1 / 60)
  assert {visual.cell.column: visual.cell_anchor for visual in runtime.visuals()} == {10: EDGE, 9: MIDDLE}


def test_a_new_shape_sends_a_resting_bee_off_like_any_move() -> None:
  runtime = grown()
  runtime.bee.interval = runtime.bee.wait = 0.1
  for _ in range(60 * 20):
    runtime.update(1 / 60)
    if runtime.bee.visible and runtime.bee.age >= runtime.bee.touchdown_time:
      break
  assert runtime.bee.visible and runtime.bee.departure is None
  runtime.move_to(CursorCell(5, 10), MIDDLE)
  assert runtime.bee.departure is not None
