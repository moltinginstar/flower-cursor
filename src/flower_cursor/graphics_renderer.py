"""Render blended lifecycle visuals as independent Kitty graphics placements."""

from __future__ import annotations

import io
import math
import secrets
from collections.abc import Callable
from dataclasses import dataclass

from PIL import Image

from .compositor import FrameCompositor
from .geometry import FlowerLayout, ViewportGeometry, viewport_crop
from .kitty_graphics import MAX_IMAGE_ID, Hang, delete_image, delete_placement, place_image, transmit_png
from .layered import BeeVisual
from .lifecycle import CursorCell
from .pose_library import PoseLibrary
from .runtime import FlowerVisual

# How far this window's image ids reach past its randomly chosen base. The first
# of them name the anchors the wrapper plants; the rest are the flowers', two
# apiece, alternating so a replacement frame never reuses the id whose data is
# still on screen.
_ID_SPAN = 1 << 20
ANCHOR_IDS = 1 << 12


@dataclass(frozen=True, slots=True)
class _Anchor:
  """An invisible pixel in the terminal, and the cell it was planted in.

  Text scrolling by carries the pixel along, and every flower hanging on it.
  The cell is only where it started, which is what distances from it need.
  """

  image_id: int
  cell: CursorCell


class FlowerRenderer:
  """Keep Kitty placements synchronized with a flower runtime snapshot."""

  def __init__(
    self,
    pose_library: PoseLibrary,
    write: Callable[[bytes], object],
    *,
    columns: int = 5,
    rows: int = 2,
    anchor_columns: int = 3,
    anchor_rows: int = 1,
    z_index: int = 1,
    compositor: FrameCompositor | None = None,
    canvas_scale: int | None = None,
  ) -> None:
    if columns < 1 or rows < 1:
      raise ValueError("columns and rows must be positive")
    if anchor_columns < 0 or anchor_rows < 0:
      raise ValueError("anchor offsets must be non-negative")
    self.pose_library = pose_library
    self._write = write
    self._z_index = z_index
    self._placements: dict[int, tuple[object, bytes, int]] = {}
    self._anchor: _Anchor | None = None
    # Anchors still in the terminal, and which one each visual hangs on.
    self._planted: set[int] = set()
    self._hung: dict[int, _Anchor] = {}
    self._compositor = compositor
    # Supersampling belongs to whoever draws the pixels: a compositor that
    # renders at twice the cells' own resolution is the only part that
    # knows so. An explicit scale still wins, for a caller laying out a
    # frame it will resize itself, which is the one case where a renderer
    # is built with no compositor at all, to read `layout` and nothing else.
    if canvas_scale is None:
      if compositor is None:
        raise ValueError("a renderer without a compositor needs an explicit canvas_scale")
      canvas_scale = compositor.canvas_scale
    if canvas_scale < 1:
      raise ValueError("canvas scale must be positive")
    self.layout = FlowerLayout(pose_library.root_anchor, columns, rows, anchor_columns, anchor_rows, canvas_scale)
    self._cell_size = (8, 16)
    # Image ids are shared with every other program drawing into this window
    # and the protocol cannot report which are free. A base drawn per
    # renderer also keeps two flower-cursor wrappers in one window apart,
    # which a fixed base could not.
    self._image_base = 1 + secrets.randbelow(MAX_IMAGE_ID - _ID_SPAN)
    # Bases are handed out on demand and returned when a placement goes, so
    # a long session's ever-rising flower identifiers cannot alias.
    self._image_bases: dict[object, int] = {}
    self._released_bases: list[int] = []
    self._allocated_bases = 0
    # appearance -> (pixels, image id) for frames shared by many placements.
    self._shared: dict[object, tuple[bytes, int]] = {}

  @property
  def anchor_ids(self) -> tuple[int, int]:
    return self._image_base, self._image_base + ANCHOR_IDS - 1

  @property
  def image_ids(self) -> tuple[int, int]:
    """Every id this renderer or its anchors can use."""
    return self._image_base, self._image_base + _ID_SPAN - 1

  @property
  def shown(self) -> bool:
    return bool(self._placements)

  def anchor(self, image_id: int, cell: CursorCell) -> None:
    """Hang what is drawn from now on on the anchor planted at *cell*."""
    self._anchor = _Anchor(image_id, cell)
    self._planted.add(image_id)

  def forget(self) -> None:
    """Start over on a screen that no longer has anything of ours on it."""
    self._placements.clear()
    self._shared.clear()
    self._hung.clear()
    self._planted.clear()
    self._anchor = None
    self._image_bases.clear()
    self._released_bases.clear()
    self._allocated_bases = 0
    if self._compositor is not None:
      self._compositor.retain(set())

  def render(
    self,
    visuals: tuple[FlowerVisual, ...],
    current_cell: CursorCell,
    duration: float = 1 / 60,
    cell_size: tuple[int, int] | None = None,
    *,
    viewport: ViewportGeometry | None = None,
  ) -> None:
    if self._compositor is None:
      raise ValueError("this renderer was built for layout only and cannot draw")
    if viewport is not None:
      cell_size = viewport.cell_size
    if cell_size is not None and min(cell_size) > 0:
      self._cell_size = cell_size
    size = self.layout.size(self._cell_size)
    if self._anchor is None:
      return
    visible_ids: set[int] = set()
    # Visuals that declare the same appearance composite to the same frame;
    # copies of one flower are drawn once and placed many times. The pixels
    # are memoized with the frame: serializing an identical image once per
    # cursor costs a quarter of a frame at a screenful of them.
    drawn: dict[object, tuple[Image.Image, bytes]] = {}
    shared_seen: set[object] = set()
    retired: list[int] = []
    shared_ids = self._shared_ids
    for visual in visuals:
      if isinstance(visual, BeeVisual):
        if viewport is None:
          continue
        anchor = self._anchor
        frame = self._compositor.frame(visual, duration)
        left = math.floor(visual.bee.x - frame.width / 2 + 0.5)
        top = math.floor(visual.bee.y - frame.height / 2 + 0.5)
        artwork = frame.getchannel("A").getbbox()
        if artwork is None:
          continue
        frame = frame.crop(artwork)
        left += artwork[0]
        top += artwork[1]
        if viewport_crop((left, top), frame.size, viewport) is None:
          continue
        pixels = frame.tobytes()
        appearance = None
      else:
        memo = drawn.get(visual.appearance) if visual.appearance is not None else None
        if memo is None:
          frame = self._compositor.frame(visual, duration, size)
          memo = (frame, frame.tobytes())
          if visual.appearance is not None:
            drawn[visual.appearance] = memo
        frame, pixels = memo
        left, top = self.layout.origin(visual.cell, self._cell_size, visual.cell_anchor)
        appearance = visual.appearance
        anchor = self._anchor if visual.live else self._hung.get(visual.identifier, self._anchor)
      self._hung[visual.identifier] = anchor
      # Kitty cuts off whatever hangs past an edge of the window itself.
      columns, x_offset = divmod(left - anchor.cell.column * self._cell_size[0], self._cell_size[0])
      rows, y_offset = divmod(top - anchor.cell.row * self._cell_size[1], self._cell_size[1])
      hang = Hang(anchor.image_id, columns, rows, x_offset, y_offset)
      placement = (hang, frame.size, self._cell_size)
      visible_ids.add(visual.identifier)
      previous = self._placements.get(visual.identifier)
      shared = None
      if appearance is not None:
        shared = self._shared.get(appearance)
        if shared is None or shared[0] != pixels:
          if shared is not None:
            retired.append(shared[1])
          shared = (pixels, self._next_shared_id(appearance, shared))
          self._transmit(frame, image_id=shared[1], place=False)
          self._shared[appearance] = shared
          shared_ids.add(shared[1])
        shared_seen.add(appearance)
      if shared is not None:
        image_id = shared[1]
      elif previous is not None and previous[1] == pixels and previous[2] not in shared_ids:
        image_id = previous[2]
      else:
        base = self._image_base_for(visual.identifier)
        image_id = base if previous is None or previous[2] != base else base + 1
      if previous == (placement, pixels, image_id):
        continue
      z_index = self._z_index + int(isinstance(visual, BeeVisual))
      if shared is None and (previous is None or image_id != previous[2]):
        self._transmit(frame, image_id=image_id, placement_id=visual.identifier, hang=hang, z_index=z_index)
      else:
        place_image(image_id=image_id, placement_id=visual.identifier, hang=hang, z_index=z_index, write=self._write)
      if previous is not None and previous[2] != image_id and previous[2] not in retired:
        delete_placement(
          image_id=previous[2],
          placement_id=visual.identifier,
          # Freeing the data of a shared image would erase every other
          # copy; the retired image is deleted once, below.
          free_data=previous[2] not in shared_ids,
          write=self._write,
        )
      self._placements[visual.identifier] = (placement, pixels, image_id)

    for identifier in set(self._placements) - visible_ids:
      image_id = self._placements[identifier][2]
      if image_id not in retired:
        delete_placement(
          image_id=image_id,
          placement_id=identifier,
          free_data=image_id not in shared_ids,
          write=self._write,
        )
      del self._placements[identifier]
      self._release_image_base(identifier)
    for appearance in set(self._shared) - shared_seen:
      retired.append(self._shared.pop(appearance)[1])
      self._release_image_base(("shared", appearance))
    for image_id in retired:
      # One command removes the image and every placement still on it.
      delete_image(image_id=image_id, write=self._write)
    self._hung = {identifier: anchor for identifier, anchor in self._hung.items() if identifier in visible_ids}
    # Last, once nothing hangs on them any more: an anchor takes every image
    # still on it along.
    used = {anchor.image_id for anchor in self._hung.values()} | {self._anchor.image_id}
    for image_id in self._planted - used:
      delete_image(image_id=image_id, write=self._write)
    self._planted &= used
    self._compositor.retain(visible_ids)

  def clear(self) -> None:
    for identifier, (_, _, image_id) in tuple(self._placements.items()):
      if image_id not in self._shared_ids:
        delete_placement(
          image_id=image_id,
          placement_id=identifier,
          free_data=True,
          write=self._write,
        )
      self._release_image_base(identifier)
    for appearance, (_, image_id) in tuple(self._shared.items()):
      delete_image(image_id=image_id, write=self._write)
      self._release_image_base(("shared", appearance))
    for image_id in self._planted:
      delete_image(image_id=image_id, write=self._write)
    self.forget()

  @property
  def _shared_ids(self) -> set[int]:
    return {image_id for _, image_id in self._shared.values()}

  def _transmit(
    self,
    frame: Image.Image,
    *,
    image_id: int,
    placement_id: int | None = None,
    hang: Hang | None = None,
    place: bool = True,
    z_index: int | None = None,
  ) -> None:
    buffer = io.BytesIO()
    frame.save(buffer, format="PNG", compress_level=1)
    transmit_png(
      buffer.getvalue(),
      image_id=image_id,
      placement_id=placement_id,
      hang=hang,
      place=place,
      z_index=self._z_index if z_index is None else z_index,
      write=self._write,
    )

  def _next_shared_id(self, appearance: object, previous: tuple[bytes, int] | None) -> int:
    # Alternate between two ids so a replacement frame is never transmitted
    # over the id whose pixels are still on screen.
    base = self._image_base_for(("shared", appearance))
    return base if previous is None or previous[1] != base else base + 1

  def _image_base_for(self, identifier: object) -> int:
    base = self._image_bases.get(identifier)
    if base is None:
      if self._released_bases:
        base = self._released_bases.pop()
      else:
        base = self._image_base + ANCHOR_IDS + 2 * (self._allocated_bases % ((_ID_SPAN - ANCHOR_IDS) // 2))
        self._allocated_bases += 1
      self._image_bases[identifier] = base
    return base

  def _release_image_base(self, identifier: object) -> None:
    base = self._image_bases.pop(identifier, None)
    if base is not None and base not in self._released_bases:
      self._released_bases.append(base)
