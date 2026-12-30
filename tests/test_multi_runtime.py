"""One flower per declared cursor, and identical copies once that is too many."""

from __future__ import annotations

from pathlib import Path

from flower_cursor.layered import BeeVisual, LayeredRuntime
from flower_cursor.lifecycle import CursorCell
from flower_cursor.multi_runtime import MultiCursorFlowers
from flower_cursor.runtime import FlowerVisual

MANIFEST = Path("src/flower_cursor/assets/anemone/manifest.json")
# A caret on none of the cells the program has declared.
ELSEWHERE = CursorCell(row=50, column=0)


def cells(count: int) -> tuple[CursorCell, ...]:
  return tuple(CursorCell(row=index, column=index) for index in range(count))


def settle(flowers: MultiCursorFlowers, targets: tuple[CursorCell, ...]) -> None:
  # Runtimes are built a couple per tick so a burst never stalls one frame.
  for _ in range(len(targets) + 1):
    flowers.update(targets, 1 / 60)


def test_every_declared_cursor_grows_its_own_flower() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  settle(flowers, cells(4))
  visuals = flowers.visuals((), None)
  assert {visual.cell for visual in visuals} == set(cells(4))
  assert not flowers.degraded


def test_flowers_are_built_over_several_ticks_rather_than_all_at_once() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  flowers.update(cells(6), 1 / 60)
  assert len(flowers.visuals((), None)) == 2


def test_a_cursor_that_moves_leaves_its_flower_behind_to_wither() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  settle(flowers, cells(3))
  before = {visual.cell: visual.identifier for visual in flowers.visuals((), None)}
  moved = tuple(CursorCell(row=cell.row + 1, column=cell.column) for cell in cells(3))
  flowers.update(moved, 1 / 60)
  after = {visual.cell: visual.identifier for visual in flowers.visuals((), None)}
  # The runtime that served each cursor keeps serving it: the flower it grew
  # stays where it was, under the identifier it already had, and a new one
  # buds at the cursor's new cell.
  assert all(after[cell] == identifier for cell, identifier in before.items())
  assert set(moved) <= set(after)


def test_identifiers_never_collide_between_runtimes() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  settle(flowers, cells(5))
  primary = (
    FlowerVisual(identifier=1, cell=CursorCell(9, 9), pose=None, asset=None),
    FlowerVisual(identifier=2, cell=CursorCell(9, 8), pose=None, asset=None),
  )
  visuals = flowers.visuals(primary, 1)
  identifiers = [visual.identifier for visual in visuals]
  assert len(identifiers) == len(set(identifiers))


def test_a_released_identifier_is_reused_rather_than_climbing_forever() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  settle(flowers, cells(3))
  first = {visual.identifier for visual in flowers.visuals((), None)}
  flowers.reset()
  flowers.visuals((), None)
  settle(flowers, cells(3))
  assert {visual.identifier for visual in flowers.visuals((), None)} <= first


def test_too_many_cursors_get_copies_of_the_one_flower() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=2)
  flowers.update(cells(40), 1 / 60, caret=ELSEWHERE)
  assert flowers.degraded
  primary = FlowerVisual(identifier=7, cell=CursorCell(0, 0), pose=None, asset=None)
  visuals = flowers.visuals((primary,), 7)
  copies = [visual for visual in visuals if visual.appearance is not None]
  assert len(copies) == 40
  assert {visual.cell for visual in copies} == set(cells(40))
  # One appearance for the lot, so the renderer composites a single frame.
  assert len({visual.appearance for visual in copies}) == 1
  assert len({visual.identifier for visual in visuals}) == 41


def test_each_flower_and_each_copy_stands_where_its_own_cursor_points() -> None:
  anchors = (0.5, 0.0, 0.5)
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  for _ in range(4):
    flowers.update(cells(3), 1 / 60, anchors=anchors)
  assert [v.cell_anchor for v in sorted(flowers.visuals((), None), key=lambda v: v.cell.row)] == list(anchors)

  copied = MultiCursorFlowers(MANIFEST, independent_limit=2)
  copied.update(cells(3), 1 / 60, anchors=anchors, caret=ELSEWHERE)
  assert copied.degraded
  primary = FlowerVisual(identifier=7, cell=CursorCell(9, 9), pose=None, asset=None)
  copies = [v for v in copied.visuals((primary,), 7) if v.appearance is not None]
  assert [v.cell_anchor for v in copies] == list(anchors)


def test_copies_stop_once_the_cursors_fit_again() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=2)
  primary = (FlowerVisual(identifier=1, cell=CursorCell(9, 9), pose=None, asset=None),)
  flowers.update(cells(40), 1 / 60, caret=ELSEWHERE)
  assert sum(visual.appearance is not None for visual in flowers.visuals(primary, 1)) == 40
  settle(flowers, cells(2))
  assert not flowers.degraded
  assert all(visual.appearance is None for visual in flowers.visuals(primary, 1))


def test_the_visitor_belongs_to_the_real_caret_alone() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  for _ in range(400):  # far past the bee's idle delay
    flowers.update(cells(2), 1 / 30)
    assert not any(isinstance(v, BeeVisual) for v in flowers.visuals((), None))


def test_a_screen_reset_drops_every_extra_flower() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  settle(flowers, cells(3))
  flowers.reset()
  assert flowers.visuals((), None) == ()


def column(*rows: int, at: int = 5) -> tuple[CursorCell, ...]:
  return tuple(CursorCell(row=row, column=at) for row in rows)


def serving(flowers: MultiCursorFlowers) -> dict[CursorCell, int]:
  """Which runtime is on each cursor."""
  return {cell: grown.slot for cell, grown in zip(flowers._cells, flowers._grown) if grown is not None}


def test_the_carets_own_mark_gets_no_second_flower() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  marks = column(1, 2, 3, 4)
  for _ in range(5):
    flowers.update(marks, 1 / 60, caret=marks[3])
  assert {visual.cell for visual in flowers.visuals((), None)} == set(marks[:3])


def test_the_carets_own_mark_gets_no_copy_and_does_not_count_against_the_limit() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=2)
  flowers.update(column(1, 2, 3), 1 / 60, caret=CursorCell(3, 5))
  assert not flowers.degraded
  marks = column(1, 2, 3, 4)
  flowers.update(marks, 1 / 60, caret=marks[3])
  assert flowers.degraded
  primary = FlowerVisual(identifier=7, cell=marks[3], pose=None, asset=None)
  copies = [visual for visual in flowers.visuals((primary,), 7) if visual.appearance is not None]
  assert [visual.cell for visual in copies] == list(marks[:3])


def test_a_block_moving_onto_its_own_cells_keeps_each_flower_on_its_cursor() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  before = column(1, 2, 3, 4)
  for _ in range(5):
    flowers.update(before, 1 / 60, caret=before[3])
  slots = serving(flowers)
  after = column(2, 3, 4, 5)
  flowers.update(after, 1 / 60, caret=after[3])
  assert serving(flowers) == {new: slots[old] for old, new in zip(before[:3], after)}


def test_the_caret_hopping_between_marks_disturbs_only_the_two_it_hops_between() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  marks = column(1, 2, 3, 4)
  for _ in range(5):
    flowers.update(marks, 1 / 60, caret=marks[3])
  slots = serving(flowers)
  flowers.update(marks, 1 / 60, caret=marks[1])
  hopped = serving(flowers)
  assert hopped.keys() == {marks[0], marks[2], marks[3]}
  assert hopped[marks[0]] == slots[marks[0]]
  assert hopped[marks[2]] == slots[marks[2]]
  assert hopped[marks[3]] not in slots.values()


def test_a_cursor_added_or_dropped_in_the_middle_leaves_the_others_alone() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  settle(flowers, column(1, 5, 9))
  slots = serving(flowers)
  settle(flowers, column(1, 3, 5, 9))
  added = serving(flowers)
  assert {cell: added[cell] for cell in column(1, 5, 9)} == slots
  flowers.update(column(1, 3, 9), 1 / 60)
  assert serving(flowers) == {cell: added[cell] for cell in column(1, 3, 9)}


def test_a_flower_keeps_its_identifier_while_it_retires() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  settle(flowers, column(1, 5, 9))
  before = {visual.cell: visual.identifier for visual in flowers.visuals((), None)}
  flowers.update(column(1, 9), 1 / 60)
  assert {visual.cell: visual.identifier for visual in flowers.visuals((), None)} == before


def test_withered_extras_grow_back_when_the_window_returns() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  marks = column(1, 5, 9)
  settle(flowers, marks)
  slots = serving(flowers)
  flowers.begin_withering()
  # Soon enough and they are the same flowers, recovering where they stand.
  settle(flowers, marks)
  assert serving(flowers) == slots
  assert len(flowers.visuals((), None)) == 3

  flowers.begin_withering()
  for _ in range(90):
    flowers.advance(1 / 60)
  settle(flowers, marks)
  assert serving(flowers).keys() == set(marks)
  assert not set(serving(flowers).values()) & set(slots.values())


def test_extras_that_scrolled_away_do_not_come_back_to_the_cell_they_left() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=8)
  marks = column(1, 5, 9)
  settle(flowers, marks)
  slots = serving(flowers)
  flowers.begin_withering()
  for _ in range(4):
    flowers.update(marks, 1 / 60, scrolled=1)
  assert not set(serving(flowers).values()) & set(slots.values())


def test_past_the_limit_a_hidden_caret_makes_the_first_cursor_the_one_to_copy() -> None:
  primary = LayeredRuntime(MANIFEST)
  primary.move_to(CursorCell(20, 0))
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=2)

  def draw(targets, caret, frames=1):
    for _ in range(frames):
      primary.update(1 / 60)
      flowers.update(targets, 1 / 60, caret=caret)
      drawn = flowers.visuals(primary.visuals(), primary.active.flower.identifier if primary.active else None)
      assert len({visual.identifier for visual in drawn}) == len(drawn)
    return drawn

  assert len(draw(cells(4), CursorCell(20, 0), 30)) == 5
  primary.begin_withering()
  draw(cells(4), None)
  (lead,) = flowers.runtimes
  # The old copies have withered with the flower they were copied from.
  drawn = draw(cells(4), None, 120)
  assert sorted((visual.cell.row, visual.appearance is None) for visual in drawn) == [
    (0, True),
    (1, False),
    (2, False),
    (3, False),
  ]
  assert all(visual.pose == lead.active.pose for visual in drawn)

  # More cursors, moved, are still copies of the same one.
  moved = tuple(CursorCell(cell.row + 1, 5) for cell in cells(6))
  drawn = draw(moved, None, 120)
  assert flowers.runtimes == (lead,) and {visual.cell for visual in drawn} == set(moved)

  # Few enough to have their own: the copies go, and the first one's stays.
  drawn = draw(moved[:2], None, 120)
  assert flowers.runtimes[0] is lead and len(flowers.runtimes) == 2
  assert [visual.appearance for visual in drawn] == [None, None]

  # The caret comes back with too many again: copies of the caret's flower.
  draw(moved, None, 5)
  primary.move_to(CursorCell(20, 0))
  drawn = draw(moved, CursorCell(20, 0), 120)
  assert flowers.runtimes == () and len(drawn) == 7
  assert all(visual.pose == primary.active.pose for visual in drawn)


def test_copies_of_the_first_cursors_flower_wither_with_it() -> None:
  flowers = MultiCursorFlowers(MANIFEST, independent_limit=2)
  for _ in range(30):
    flowers.update(cells(4), 1 / 60)
    assert len(flowers.visuals((), None)) == 4
  flowers.begin_withering()
  flowers.advance(0.2)
  assert len(flowers.visuals((), None)) == 4
  for _ in range(120):
    flowers.advance(1 / 60)
    left = flowers.visuals((), None)
  assert left == () and not flowers.animating
