"""Everything that turns a window's cursor into pixels, for the renderer.

The wrapper passes bytes between the terminal and the shell and never draws; it
tells a renderer process where the cursor is, and that process keeps one
`LocalDrawing` per window. Nothing in this module reads the terminal; it is told
the cursor, the viewport and the screen resets, and writes graphics bytes.

Importing it is cheap, because the wrapper needs `Recipe`. Pillow and the
artwork are loaded when a `LocalDrawing` is built, which only a renderer does.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .geometry import ViewportGeometry
from .lifecycle import CursorCell

if TYPE_CHECKING:
  from .layered import ArtworkCache


@dataclass(frozen=True, slots=True)
class Recipe:
  """What a window's drawing is built from, in a form that crosses a socket."""

  # Every flower the window can grow, as a manifest and its catalog name
  # (None for artwork of the user's own), and how a bud picks among them.
  flowers: tuple[tuple[str, str | None], ...]
  order: str
  bee: float | None
  unique_flowers: int
  volume: float

  @property
  def manifest(self) -> str:
    """The first flower's manifest, which is the one a fixed window grows."""
    return self.flowers[0][0]

  @classmethod
  def from_settings(cls, settings, volume: float) -> Recipe:
    return cls(
      # Absolute: the renderer does not share this window's directory.
      flowers=tuple((str(Path(manifest).absolute()), name) for manifest, name in settings.flowers),
      order=settings.order,
      bee=settings.bee,
      unique_flowers=settings.unique_flowers,
      volume=volume,
    )

  def to_json(self) -> dict:
    return asdict(self)

  @classmethod
  def from_json(cls, data: dict) -> Recipe:
    return cls(
      flowers=tuple((str(manifest), None if name is None else str(name)) for manifest, name in data["flowers"]),
      order=str(data["order"]),
      bee=None if data["bee"] is None else float(data["bee"]),
      unique_flowers=int(data["unique_flowers"]),
      volume=float(data["volume"]),
    )


def _open_buzz(volume: float, report, open_device):
  """The wingbeat audio, or None if this machine will not play it.

  Audio is an accessory to a cursor: a backend that cannot be imported,
  opened or started costs the user a word in *report*, never the window.
  """
  if volume <= 0:
    return None
  try:
    from .buzz import BeeBuzz

    options = {} if open_device is None else {"open_device": open_device}
    candidate = BeeBuzz(volume=volume, report=report, **options)
    return candidate if candidate.start() else None
  # The bee's sound is optional, so no failure to start it may cost the flower.
  except Exception as error:  # noqa: BLE001
    report(f"flower-cursor: no bee audio ({error})")
    return None


class LocalDrawing:
  """One window's flowers, bee, buzz and Kitty placements."""

  def __init__(
    self,
    recipe: Recipe,
    write: Callable[[bytes], object],
    *,
    report: Callable[[str], None],
    open_device=None,
    artwork: Callable[[Path, str | None], ArtworkCache] | None = None,
  ) -> None:
    from .garden import Garden
    from .graphics_renderer import FlowerRenderer
    from .layered import GardenCompositor, LayeredRuntime
    from .multi_runtime import MultiCursorFlowers

    # One garden for every cursor in the window, so a cycle carries on
    # from one cursor's bud to the next rather than each starting over.
    garden = Garden(tuple((Path(manifest), name) for manifest, name in recipe.flowers), recipe.order)
    manifest = garden.first.manifest
    self.runtime = LayeredRuntime(
      manifest,
      bee=recipe.bee is not None,
      bee_interval=recipe.bee if recipe.bee is not None else 0.0,
      garden=garden,
    )
    compositor = GardenCompositor(garden.first, artwork=artwork)
    self.flowers = MultiCursorFlowers(manifest, independent_limit=recipe.unique_flowers, garden=garden)
    self.renderer = FlowerRenderer(self.runtime.pose_library, write, compositor=compositor)
    self.buzz = _open_buzz(recipe.volume, report, open_device)
    self._scrolled = 0

  def move_to(
    self, cell: CursorCell, cell_anchor: float, anchor_id: int, anchor_offset: int = 0, scrolled: int = 0
  ) -> None:
    """The caret is at *cell*, and the anchor *anchor_id* went *anchor_offset* columns past it.

    *cell_anchor* is how far across the cell it stands; see `cursor_shape`.
    *scrolled* counts the times the text has scrolled, taking with it every
    flower that is not under a cursor.
    """
    self.anchor_at(cell, anchor_id, anchor_offset, scrolled)
    self.runtime.move_to(cell, cell_anchor, scrolled)

  def anchor_at(self, cell: CursorCell, anchor_id: int, anchor_offset: int = 0, scrolled: int = 0) -> None:
    """The same, for a caret that is hidden: only the other cursors' flowers hang there."""
    self._scrolled = scrolled
    self.renderer.anchor(anchor_id, CursorCell(cell.row, cell.column + anchor_offset))

  def screen_reset(self) -> None:
    """The child erased or switched the screen; the flowers on it are gone."""
    self.renderer.forget()
    self.runtime.reset()
    self.flowers.reset()

  def wither(self) -> None:
    """Leave the way flowers leave: the bee goes quiet and everything wilts."""
    self.caret_gone()
    self.flowers.begin_withering()

  def caret_gone(self) -> None:
    """The child hid the caret: its flower and the bee leave, and the others stay."""
    if self.buzz is not None:
      self.buzz.mute()
    self.runtime.begin_withering()

  def tick(
    self,
    duration: float,
    cell: CursorCell | None,
    window_size: tuple[int, int, int, int] | None,
    drawing: bool,
    cells: tuple[CursorCell, ...],
    anchors: tuple[float, ...] = (),
    *,
    caret: bool = True,
  ) -> None:
    """Draw a frame: the caret at *cell*, and the cursors the child declared.

    *cells* may include the caret's own, which has its flower already, unless
    the child has hidden the caret and *caret* is false.
    *anchors* is how far across its cell each of *cells* is.
    """
    if cell is None or window_size is None:
      # Nowhere to draw, which must not leave a bee buzzing.
      if self.buzz is not None:
        self.buzz.update(self.runtime.bee, audible=False)
      return
    viewport = ViewportGeometry.measured(*window_size)
    self.runtime.set_geometry(viewport, self.renderer.layout)
    self.runtime.update(duration)
    visuals = self.runtime.visuals()
    if drawing:
      self.flowers.update(cells, duration, caret=cell if caret else None, anchors=anchors, scrolled=self._scrolled)
    else:
      # Nothing is paired to a cursor any more, so the flowers left
      # behind only have to finish leaving.
      self.flowers.advance(duration)
    active = self.runtime.active
    visuals = self.flowers.visuals(visuals, active.flower.identifier if active else None)
    self.renderer.render(visuals, cell, duration, viewport=viewport)
    if self.buzz is not None:
      self.buzz.update(self.runtime.bee, audible=drawing and caret)

  @property
  def shown(self) -> bool:
    """Whether anything of ours is on the screen."""
    return self.renderer.shown

  def wants_tick(self) -> bool:
    """Whether an unfocused window still has something left to draw, or to hear."""
    return (
      self.runtime.animating
      or self.flowers.animating
      # Each tick tells the buzz what to play, and it stops its device
      # only once a tick has seen it fall silent.
      or (self.buzz is not None and self.buzz.playing)
    )

  def close(self) -> None:
    """Take the images down, then let the buzz fade. Safe to call twice."""
    self.renderer.clear()
    if self.buzz is not None:
      self.buzz.close()
