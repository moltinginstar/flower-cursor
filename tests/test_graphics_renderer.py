from dataclasses import replace
from random import Random

import pytest
from graphics import commands, drawn
from PIL import Image

from flower_cursor.geometry import ViewportGeometry
from flower_cursor.graphics_renderer import FlowerRenderer
from flower_cursor.layered import BeeVisual, LayeredCompositor, LayeredRuntime
from flower_cursor.lifecycle import CursorCell
from flower_cursor.pose_library import PoseLibrary
from flower_cursor.settings import DEFAULT_MANIFEST

A = CursorCell(4, 8)
B = CursorCell(4, 20)
# The layered artwork is authored at 256px and supersampled, so the renderer
# reserves two canvas pixels per terminal pixel: a 5x2 cell frame at 16x33 is
# 144x128, not the 72x64 the retired flat atlas drew.
NATIVE = (144, 128)
# The copies tests place one already-composed visual many times, so they need a
# library to lay out against and never sample from it.
_LIBRARY = PoseLibrary.from_manifest(DEFAULT_MANIFEST)


def grown() -> tuple[LayeredRuntime, LayeredCompositor]:
  """A part-grown flower at A, with the compositor that actually draws it.

  These tests assert on the bytes Kitty receives, so the pair has to be the
  live one rather than a stand-in; the bee is seeded so a frame never gains
  an extra placement between runs.
  """
  runtime = LayeredRuntime(DEFAULT_MANIFEST, bee_rng=Random(0))
  runtime.move_to(A)
  runtime.update(0.35)
  return runtime, LayeredCompositor(DEFAULT_MANIFEST)


def hanging_at(cell: CursorCell, compositor=None, library: PoseLibrary = _LIBRARY, **options):
  """A renderer whose anchor was planted at *cell*, and everything it writes."""
  written: list[bytes] = []
  renderer = FlowerRenderer(
    library, written.append, compositor=compositor or LayeredCompositor(DEFAULT_MANIFEST), **options
  )
  first, _ = renderer.anchor_ids
  renderer.anchor(first, cell)
  return renderer, written


@pytest.mark.parametrize("anchored", [A, B, CursorCell(0, 0)])
def test_the_root_stands_at_its_cell_wherever_the_anchor_is(anchored: CursorCell) -> None:
  runtime, compositor = grown()
  renderer, written = hanging_at(anchored, compositor)

  renderer.render(runtime.visuals(), B, cell_size=(16, 33))

  output = b"".join(written)
  (picture,) = drawn(output, lambda _: anchored, (16, 33))
  root = runtime.pose_library.root_anchor
  assert abs(picture.x + root[0] * picture.image.width - A.column * 16) <= 0.5
  assert picture.y // 33 == A.row - 1
  assert picture.image.size == NATIVE
  assert picture.image.mode == "RGBA"
  assert picture.parameters["p"] == str(runtime.visuals()[0].identifier)
  assert picture.parameters["C"] == "1"
  assert picture.parameters["z"] == "1"
  assert "c" not in picture.parameters and "r" not in picture.parameters
  # Only graphics commands: the program's cursor is neither moved nor saved.
  assert output.startswith(b"\x1b_G") and output.endswith(b"\x1b\\")
  assert b"\x1b[" not in output


def test_expanded_canvas_preserves_root_position_and_native_flower_scale() -> None:
  runtime, _ = grown()
  old_root = runtime.pose_library.root_anchor
  expanded = PoseLibrary(runtime.pose_library.assets, root_anchor=(old_root[0] / 2 + 0.25, old_root[1] / 2))
  asked = []

  class ExpandedCompositor:
    def frame(self, visual, duration, size=None):
      asked.append(size)
      return Image.new("RGBA", size)

    def retain(self, identifiers):
      pass

  renderer, written = hanging_at(A, ExpandedCompositor(), expanded, canvas_scale=2)
  renderer.render(runtime.visuals(), A, cell_size=(16, 33))
  (picture,) = drawn(b"".join(written), lambda _: A, (16, 33))
  assert asked == [picture.image.size] == [(144, 128)]
  assert abs(picture.x + expanded.root_anchor[0] * picture.image.width - A.column * 16) <= 0.5
  assert picture.y // 33 == A.row - 1
  assert expanded.root_anchor[1] * picture.image.height == pytest.approx(old_root[1] * 64)


def test_renderer_skips_unchanged_pixels_and_alternates_two_image_slots() -> None:
  runtime, compositor = grown()
  renderer, writes = hanging_at(A, compositor)
  renderer.render(runtime.visuals(), A)
  first_id = commands(b"".join(writes))[0][0]["i"]
  writes.clear()
  renderer.render(runtime.visuals(), A)
  assert writes == []

  image_ids = [first_id]
  for _ in range(2):
    runtime.update(0.15)
    writes.clear()
    renderer.render(runtime.visuals(), A)
    operations = [p for p, _ in commands(b"".join(writes)) if "a" in p]
    assert [p["a"] for p in operations] == ["T", "d"]
    assert operations[1]["i"] == image_ids[-1]
    assert operations[1]["d"] == "I"
    image_ids.append(operations[0]["i"])
  assert image_ids[0] != image_ids[1]
  assert image_ids[0] == image_ids[2]


def test_each_flower_owns_its_image_even_when_the_pose_is_shared() -> None:
  runtime, compositor = grown()
  visual = runtime.visuals()[0]
  other = replace(visual, identifier=visual.identifier + 1, cell=B)
  renderer, writes = hanging_at(A, compositor)

  renderer.render((visual, other), B)

  transfers = [p for p, _ in commands(b"".join(writes)) if p.get("a") == "T"]
  assert len(transfers) == 2
  assert len({p["i"] for p in transfers}) == 2
  assert {int(p["p"]) for p in transfers} == {visual.identifier, other.identifier}


def test_the_bee_hangs_on_the_anchor_the_caret_has_now() -> None:
  viewport = ViewportGeometry(30, 100, 1600, 990)
  runtime, compositor = grown()
  renderer, writes = hanging_at(A, compositor)
  runtime.set_geometry(viewport, renderer.layout)
  runtime.bee.interval = runtime.bee.wait = 1.0
  for _ in range(180):
    runtime.update(1 / 60)
  (visitor,) = (visual for visual in runtime.visuals() if isinstance(visual, BeeVisual))
  renderer.render((visitor,), A, viewport=viewport)
  second = renderer.anchor_ids[1]
  renderer.anchor(second, B)
  writes.clear()
  renderer.render((visitor,), B, viewport=viewport)
  (placed,) = [p for p, _ in commands(b"".join(writes)) if p.get("a") == "p"]
  assert placed["P"] == str(second)


@pytest.mark.parametrize("clear", [False, True])
def test_renderer_frees_removed_images_and_cleanup_is_idempotent(clear: bool) -> None:
  runtime, compositor = grown()
  renderer, writes = hanging_at(A, compositor)
  renderer.render(runtime.visuals(), A)
  image_id = commands(b"".join(writes))[0][0]["i"]
  writes.clear()

  if clear:
    renderer.clear()
  else:
    renderer.render((), A)

  operations = [parameters for parameters, _ in commands(b"".join(writes))]
  assert operations.pop(0) == {"a": "d", "d": "I", "i": image_id, "q": "2"}
  # The anchor stays for the next flower, and goes once there will be none.
  anchor = {"a": "d", "d": "I", "i": str(renderer.anchor_ids[0]), "q": "2"}
  assert operations == ([anchor] if clear else [])
  assert not renderer.shown
  renderer.clear()
  writes.clear()
  renderer.clear()
  assert writes == []


def test_a_wiped_screen_gets_the_unchanged_frame_again_once_there_is_an_anchor() -> None:
  runtime, compositor = grown()
  renderer, writes = hanging_at(A, compositor)
  renderer.render(runtime.visuals(), A)
  writes.clear()

  renderer.forget()
  assert not renderer.shown
  renderer.render(runtime.visuals(), A)
  # Nothing to hang on yet, and nothing of the old screen's to delete.
  assert writes == []

  first, _ = renderer.anchor_ids
  renderer.anchor(first + 1, A)
  renderer.render(runtime.visuals(), A)
  (picture,) = drawn(b"".join(writes), lambda _: A, (10, 20))
  assert picture.parameters["P"] == str(first + 1)


def test_a_flower_left_behind_keeps_its_anchor_until_it_is_gone() -> None:
  """The text it stood on may scroll; what hangs on the old anchor goes along."""
  runtime, compositor = grown()
  renderer, writes = hanging_at(A, compositor)
  first, _ = renderer.anchor_ids
  renderer.render(runtime.visuals(), A)
  runtime.move_to(B)
  renderer.anchor(first + 1, B)
  parents: dict[str, set[str]] = {}
  for _ in range(6):
    runtime.update(0.05)
    writes.clear()
    renderer.render(runtime.visuals(), B)
    for parameters, _ in commands(b"".join(writes)):
      assert parameters.get("i") not in {str(first), str(first + 1)}
      if "P" in parameters:
        parents.setdefault(parameters["p"], set()).add(parameters["P"])
  old, new = sorted(parents, key=int)
  assert parents == {old: {str(first)}, new: {str(first + 1)}}

  writes.clear()
  renderer.render(tuple(visual for visual in runtime.visuals() if visual.live), B)
  deleted = [parameters["i"] for parameters, _ in commands(b"".join(writes)) if parameters["a"] == "d"]
  # Last, because deleting an anchor deletes what hangs on it.
  assert deleted[-1] == str(first)
  assert len(deleted) == 2


def test_a_live_flower_moves_to_each_new_anchor_without_being_sent_again() -> None:
  runtime, compositor = grown()
  renderer, writes = hanging_at(A, compositor)
  first, _ = renderer.anchor_ids
  renderer.render(runtime.visuals(), A)
  writes.clear()
  renderer.anchor(first + 1, A)
  renderer.render(runtime.visuals(), A)
  operations = [parameters for parameters, _ in commands(b"".join(writes))]
  assert [(p["a"], p.get("P"), p["i"] == str(first)) for p in operations] == [
    ("p", str(first + 1), False),
    ("d", None, True),
  ]


def test_cell_resize_reuploads_native_pixel_geometry() -> None:
  runtime, compositor = grown()
  renderer, writes = hanging_at(A, compositor)
  renderer.render(runtime.visuals(), A, cell_size=(8, 16))
  assert drawn(b"".join(writes), lambda _: A, (8, 16))[0].image.size == (66, 60)
  writes.clear()
  renderer.render(runtime.visuals(), A, cell_size=(16, 33))
  assert drawn(b"".join(writes), lambda _: A, (16, 33))[0].image.size == NATIVE


def test_a_flower_past_the_left_edge_is_left_for_kitty_to_cut_off() -> None:
  cell = CursorCell(4, 0)
  runtime = LayeredRuntime(DEFAULT_MANIFEST, bee_rng=Random(0))
  runtime.move_to(cell)
  runtime.update(0.35)
  renderer, writes = hanging_at(cell)
  renderer.render(runtime.visuals(), cell, cell_size=(16, 33))

  (picture,) = drawn(b"".join(writes), lambda _: cell, (16, 33))
  assert picture.image.size == NATIVE
  assert int(picture.parameters["H"]) < 0
  # Offsets within a cell cannot be negative, so the cells carry the sign.
  assert 0 <= int(picture.parameters["X"]) < 16 and 0 <= int(picture.parameters["Y"]) < 33
  assert abs(picture.x + runtime.pose_library.root_anchor[0] * NATIVE[0]) <= 0.5


def test_two_renderers_in_one_window_do_not_share_image_ids() -> None:
  """Nested wrappers draw into the same id namespace, so bases must differ."""
  runtime, compositor = grown()

  bases = set()
  for _ in range(8):
    renderer, writes = hanging_at(A, compositor)
    renderer.render(runtime.visuals(), A)
    bases.add(int(commands(b"".join(writes))[0][0]["i"]))

  assert len(bases) == 8
  # Low ids are what a program picks when it assumes it owns the window.
  assert min(bases) > 0xFFFF


def _copies(count: int):
  """One flower's visual stamped at many cells, as the copies path produces."""
  runtime, _ = grown()
  source = runtime.visuals()[0]
  return tuple(
    replace(
      source,
      identifier=index + 1,
      cell=CursorCell(row=2 + index, column=10),
      appearance="one-flower",
    )
    for index in range(count)
  )


def test_copies_of_one_flower_are_transmitted_once_and_placed_many_times() -> None:
  renderer, written = hanging_at(A)
  renderer.render(_copies(40), CursorCell(row=2, column=10))
  output = b"".join(written)
  assert output.count(b"a=t,") == 1
  assert output.count(b"a=T,") == 0
  assert output.count(b"a=p,") == 40
  # The whole frame stays far below what 40 separate transmissions would cost.
  assert len(output) < 40_000, len(output)


def test_a_copied_frame_replaces_itself_without_erasing_its_other_copies() -> None:
  renderer, written = hanging_at(A)
  renderer.render(_copies(5), CursorCell(row=2, column=10))
  written.clear()
  moved = tuple(replace(visual, cell=CursorCell(row=visual.cell.row, column=11)) for visual in _copies(5))
  renderer.render(moved, CursorCell(row=2, column=11))
  output = b"".join(written)
  # Moving the copies re-places them; nothing frees the image they share.
  assert b"d=I" not in output
  assert output.count(b"a=p,") == 5


def test_dropping_the_copies_frees_the_image_they_shared() -> None:
  renderer, written = hanging_at(A)
  renderer.render(_copies(5), CursorCell(row=2, column=10))
  written.clear()
  renderer.render((), CursorCell(row=2, column=10))
  assert b"d=I" in b"".join(written)


def test_clearing_returns_the_shared_image_ids_for_reuse() -> None:
  """A cleared screen must not strand the ids its copies held.

  Bases are drawn from a bounded span, so leaking one per clear would
  eventually wrap the allocator onto ids still in use.
  """
  renderer, _ = hanging_at(A)
  for _ in range(3):
    renderer.anchor(renderer.anchor_ids[0], A)
    renderer.render(_copies(5), CursorCell(row=2, column=10))
    renderer.clear()
  assert renderer._image_bases == {}
  assert renderer._allocated_bases == 0
