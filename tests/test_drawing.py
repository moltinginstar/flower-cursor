"""What one window's drawing passes on to its flowers, its bee and its buzz."""

from __future__ import annotations

import pytest

from flower_cursor.drawing import LocalDrawing, Recipe
from flower_cursor.lifecycle import CursorCell
from flower_cursor.settings import DEFAULT_MANIFEST

SIZE = (30, 100, 1600, 990)
A = CursorCell(5, 10)
OTHERS = (CursorCell(7, 1), CursorCell(8, 1))


class Buzz:
  playing = False

  def __init__(self) -> None:
    self.heard = []

  def mute(self) -> None:
    self.heard.append("mute")

  def update(self, bee, *, audible: bool) -> None:
    self.heard.append(audible)


@pytest.fixture
def drawing() -> LocalDrawing:
  """A window with a flower at the caret and at two other cursors."""
  recipe = Recipe(flowers=((str(DEFAULT_MANIFEST), None),), order="fixed", bee=None, unique_flowers=4, volume=0.0)
  drawing = LocalDrawing(recipe, lambda data: None, report=print)
  drawing.buzz = Buzz()
  drawing.move_to(A, 0.0, drawing.renderer.anchor_ids[0])
  tick(drawing, 10)
  assert len(drawing.renderer._placements) == 3
  return drawing


def tick(drawing: LocalDrawing, frames: int, focused: bool = True) -> None:
  for _ in range(frames):
    drawing.tick(1 / 60, A, SIZE, focused, OTHERS)


def test_a_screen_reset_leaves_no_flower_behind(drawing) -> None:
  drawing.screen_reset()
  assert drawing.runtime.visuals() == () and drawing.flowers.visuals((), None) == ()
  assert not drawing.shown


def test_every_flower_withers_with_the_focus_and_the_buzz_goes_quiet(drawing) -> None:
  drawing.buzz.heard.clear()
  drawing.wither()
  assert drawing.buzz.heard == ["mute"]
  tick(drawing, 1, focused=False)
  # Still there, on their way out.
  assert drawing.shown and drawing.wants_tick()
  tick(drawing, 90, focused=False)
  assert not drawing.shown and not drawing.wants_tick()
  assert set(drawing.buzz.heard[1:]) == {False}
  tick(drawing, 1)
  assert drawing.buzz.heard[-1] is True


def test_hiding_the_caret_takes_only_its_own_flower(drawing) -> None:
  others = set(drawing.flowers.runtimes)
  drawing.buzz.heard.clear()
  drawing.caret_gone()
  for _ in range(90):
    drawing.anchor_at(CursorCell(20, 0), drawing.renderer.anchor_ids[1])
    drawing.tick(1 / 60, CursorCell(20, 0), SIZE, True, OTHERS, caret=False)
  assert drawing.buzz.heard[0] == "mute" and set(drawing.buzz.heard[1:]) == {False}
  assert drawing.runtime.visuals() == ()
  assert len(drawing.renderer._placements) == 2
  assert set(drawing.flowers.runtimes) == others and all(runtime.active for runtime in others)


def test_the_anchor_is_where_the_wrapper_says_it_went(drawing) -> None:
  second = drawing.renderer.anchor_ids[1]
  drawing.move_to(CursorCell(5, 99), 0.0, second, 1)
  assert drawing.renderer._anchor.image_id == second
  assert drawing.renderer._anchor.cell == CursorCell(5, 100)


def test_no_flower_recovers_where_the_text_has_scrolled(drawing) -> None:
  anchor = drawing.renderer.anchor_ids[0]
  drawing.wither()
  before = {id(flower) for flower in drawing.runtime.flowers}
  drawing.move_to(A, 0.0, anchor, 0, 1)
  tick(drawing, 3)
  assert id(drawing.runtime.active) not in before
  # Three on their way out where they went, and three new ones.
  assert len(drawing.renderer._placements) == 6
