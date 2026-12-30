"""Give every logical cursor its own flower, degrading to copies under load.

One `LayeredRuntime` drives one caret, so a window showing several cursors
needs several of them. They are kept here rather than inside `LayeredRuntime`
so the single-cursor path doesn't have to know about them.

Beyond `independent_limit` simultaneous cursors the per-cursor runtimes are
dropped and the primary flower is stamped at every cursor instead: identical
copies, which is still a flower at every cursor rather than Kitty's own. When
that flower withers with nothing taking its place, its copies wither with it,
and when few enough cursors are left the copies wither on their own.

An editor usually declares the caret's own cell along with the rest. That
cursor keeps its place in the pairing but gets no flower here, because the
window's primary flower is already on it.

An application can also hide the caret and keep its other cursors. The primary
flower is gone then, so past the limit the first cursor grows one of its own
and the rest are copies of that.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from .bee import NoBee
from .garden import Garden
from .layered import LayeredRuntime, LayeredVisual
from .lifecycle import CursorCell
from .runtime import FlowerVisual
from .settings import DEFAULT_UNIQUE_FLOWERS as DEFAULT_INDEPENDENT_LIMIT

# Building a runtime parses the manifest, so a burst of new cursors is spread
# over a few ticks rather than stalling one of them.
_BUILDS_PER_TICK = 2
_PRIMARY = 0
_FIRST_SLOT = 1


@dataclass(frozen=True, slots=True)
class _Grown:
  """A runtime and the slot its flowers are numbered under.

  The slot is the runtime's for life, whichever cursor it serves and also
  while it withers, so its flowers keep their Kitty placements throughout.
  """

  slot: int
  runtime: LayeredRuntime


@dataclass(frozen=True, slots=True)
class _Copies:
  """Which flower was copied, and the cell and anchor of each copy.

  *source* is the runtime it grows in, or None if that is the window's primary.

  They are numbered under a slot of their own, from the first one to the last
  petal of the withering, so they too keep their placements throughout.
  """

  slot: int
  original: int
  places: tuple[tuple[CursorCell, float], ...]
  source: LayeredRuntime | None = None

  def find(self, primary: tuple[FlowerVisual, ...]) -> FlowerVisual | None:
    """The flower that was copied, as long as there is anything left of it."""
    visuals = primary if self.source is None else self.source.visuals()
    return next((visual for visual in visuals if visual.identifier == self.original), None)

  def of(self, flower: FlowerVisual) -> list[FlowerVisual]:
    return [
      replace(flower, identifier=index, cell=cell, appearance=(self.slot, self.original), cell_anchor=anchor)
      for index, (cell, anchor) in enumerate(self.places)
    ]


def _distance(one: CursorCell, other: CursorCell) -> int:
  # A cursor is far likelier to have moved along its line than off it.
  return abs(one.row - other.row) * 1000 + abs(one.column - other.column)


def _pair(old: tuple[CursorCell, ...], new: tuple[CursorCell, ...]) -> list[int | None]:
  """Which of *old* each of *new* carries on from, both in screen order.

  Cursors move together and do not overtake each other, so an unchanged
  number of them pairs off in order, however far they went: a column of
  cursors going down a line lands on its own neighbors' cells, and pairing
  by position would leave all but one still and send that one across the
  block. Only when some came or went is there a question of which, and the
  answer is the order-preserving pairing that moves the rest the least.
  """
  if len(old) == len(new):
    return list(range(len(new)))
  if len(old) > len(new):
    pairs: list[int | None] = [None] * len(new)
    for index, match in enumerate(_pair(new, old)):
      if match is not None:
        pairs[match] = index
    return pairs
  # best[j] is the least total distance pairing all of *old* so far within
  # the first j of *new*; every old cursor has a partner, so skipping is free.
  best = [0] * (len(new) + 1)
  taken: list[list[bool]] = []
  for cell in old:
    row: list[float] = [math.inf]
    choice = [False]
    for index, candidate in enumerate(new):
      paired = best[index] + _distance(cell, candidate)
      choice.append(paired < row[index])
      row.append(min(paired, row[index]))
    best = row
    taken.append(choice)
  pairs = [None] * len(new)
  column = len(new)
  for index in range(len(old) - 1, -1, -1):
    while not taken[index][column]:
      column -= 1
    column -= 1
    pairs[column] = index
  return pairs


class MultiCursorFlowers:
  """Flowers for the extra cursors an application declared."""

  def __init__(
    self,
    manifest: Path,
    *,
    independent_limit: int = DEFAULT_INDEPENDENT_LIMIT,
    build: Callable[..., LayeredRuntime] = LayeredRuntime,
    garden: Garden | None = None,
  ) -> None:
    if independent_limit < 0:
      raise ValueError("independent_limit must be non-negative")
    self._manifest = manifest
    # The window's own garden, so every cursor's buds take their turn in
    # one cycle. Without one, each runtime grows the manifest's flower.
    self._garden = garden
    self._limit = independent_limit
    self._build = build
    # One place per cell, in the same order: None for the caret's own cursor
    # and for any whose runtime is still to be built.
    self._cells: tuple[CursorCell, ...] = ()
    self._grown: list[_Grown | None] = []
    self._retiring: list[_Grown] = []
    self._next_slot = _FIRST_SLOT
    self._caret: CursorCell | None = None
    self._anchors: dict[CursorCell, float] = {}
    self._copies: _Copies | None = None
    # Copies no cursor needs any more, each lot withering as the one flower
    # in the runtime it is with.
    self._leaving: list[tuple[_Copies, LayeredRuntime]] = []
    self._identifiers: dict[tuple[int, int], int] = {}
    self._released: list[int] = []
    self._next_identifier = 1

  @property
  def runtimes(self) -> tuple[LayeredRuntime, ...]:
    """The runtimes serving a cursor, in screen order."""
    return tuple(grown.runtime for grown in self._grown if grown is not None)

  @property
  def _extra(self) -> tuple[CursorCell, ...]:
    """The declared cursors that need a flower from here: all but the caret's."""
    return tuple(cell for cell in self._cells if cell != self._caret)

  @property
  def degraded(self) -> bool:
    return len(self._extra) > self._limit

  @property
  def _lead(self) -> _Grown | None:
    """The first cursor's flower, when it is the one the others are copies of."""
    return self._grown[0] if self.degraded and self._caret is None else None

  def reset(self) -> None:
    self._grown.clear()
    self._retiring.clear()
    self._cells = ()
    self._copies = None
    self._leaving.clear()

  @property
  def animating(self) -> bool:
    withering = (*(grown.runtime for grown in self._retiring), *(runtime for _, runtime in self._leaving))
    return any(runtime.animating for runtime in (*self.runtimes, *withering))

  def begin_withering(self) -> None:
    """Wither every extra flower, keeping it drawn until it is gone."""
    self._retire_from(0)

  def _retire_from(self, first: int) -> None:
    for index in range(first, len(self._grown)):
      self._retire(self._grown[index])
      self._grown[index] = None

  def _retire(self, grown: _Grown | None) -> None:
    if grown is not None:
      grown.runtime.begin_withering()
      self._retiring.append(grown)

  def advance(self, duration: float) -> None:
    """Carry withering flowers forward without pairing them to cursors."""
    self._advance_retiring(duration)

  def _advance_retiring(self, duration: float) -> None:
    for grown in self._retiring:
      grown.runtime.update(duration)
    self._retiring = [grown for grown in self._retiring if grown.runtime.animating]
    for _, runtime in self._leaving:
      runtime.update(duration)
    self._leaving = [(copies, runtime) for copies, runtime in self._leaving if runtime.animating]

  def update(
    self,
    cells: tuple[CursorCell, ...],
    duration: float,
    caret: CursorCell | None = None,
    anchors: tuple[float, ...] = (),
    scrolled: int = 0,
  ) -> None:
    """Serve *cells*, in screen order, leaving *caret*'s own to the primary.

    There is no *caret* while the application has it hidden.

    *anchors* says where in its cell each of them stands, in the same order,
    and *scrolled* how often the text has scrolled so far.
    """
    self._anchors = dict(zip(cells, anchors, strict=False))
    self._advance_retiring(duration)
    if cells != self._cells:
      self._follow(cells)
    self._caret = caret
    if self.degraded:
      # The copies take over at the same cells, so these leave the way
      # every other flower leaves rather than blinking out.
      served = 0 if caret is not None else 1
      self._retire_from(served)
      cells = cells[:served]
    builds = _BUILDS_PER_TICK
    for index, cell in enumerate(cells):
      grown = self._grown[index]
      if cell == caret:
        self._retire(grown)
        self._grown[index] = None
        continue
      anchor = self._anchors.get(cell, 0.0)
      if grown is None:
        grown = self._recover(cell, anchor, scrolled)
        if grown is None:
          if not builds:
            continue
          builds -= 1
          grown = self._grow()
        self._grown[index] = grown
      grown.runtime.move_to(cell, anchor, scrolled)
      grown.runtime.update(duration)

  def _recover(self, cell: CursorCell, anchor: float, scrolled: int) -> _Grown | None:
    """Take back the runtime whose flower is still withering at this spot."""
    for index, grown in enumerate(self._retiring):
      if grown.runtime.withering_at(cell, anchor, scrolled) is not None:
        return self._retiring.pop(index)
    return None

  def _grow(self) -> _Grown:
    runtime = self._build(self._manifest) if self._garden is None else self._build(self._manifest, garden=self._garden)
    runtime.bee = NoBee()
    return _Grown(self._take_slot(), runtime)

  def _take_slot(self) -> int:
    slot, self._next_slot = self._next_slot, self._next_slot + 1
    return slot

  def _follow(self, cells: tuple[CursorCell, ...]) -> None:
    """Carry each runtime over to where its own cursor went."""
    lead = self._lead
    if lead is not None and cells:
      self._grown = [lead, *[None] * (len(cells) - 1)]
    elif any(self._grown):
      left = dict(enumerate(self._grown))
      self._grown = [None if old is None else left.pop(old) for old in _pair(self._cells, cells)]
      for grown in left.values():
        self._retire(grown)
    else:
      self._grown = [None] * len(cells)
    self._cells = cells

  def visuals(self, primary: tuple[FlowerVisual, ...], stamp: int | None) -> tuple[FlowerVisual, ...]:
    """Renumber *primary*'s visuals and append one set per extra cursor.

    *stamp* is the flower the caret is on, which is the one to copy. Without
    one the caret has gone, and the copies stay on the flower it left until
    the first cursor has one to copy instead.

    Identifiers have to be unique across every runtime because the renderer
    uses them as Kitty placement ids, and each runtime numbers its own
    flowers from one.
    """
    live: set[tuple[int, int]] = set()
    visuals = [self._renumber(_PRIMARY, visual, live) for visual in primary]
    source, copied = None, self._extra
    if self._lead is not None:
      source, copied = self._lead.runtime, self._extra[1:]
      stamp = source.active.flower.identifier
    if self._copies is not None:
      fit = not self.degraded and (stamp is not None or self._caret is None)
      if fit or (stamp is not None and self._copies.source is not source):
        self._let_go(self._copies, primary)
        self._copies = None
    if stamp is not None and self.degraded:
      slot = self._take_slot() if self._copies is None else self._copies.slot
      places = tuple((cell, self._anchors.get(cell, 0.0)) for cell in copied)
      self._copies = _Copies(slot, stamp, places, source)
    if self._copies is not None:
      original = self._copies.find(primary)
      if original is None:
        self._copies = None
      else:
        for visual in self._copies.of(original):
          visuals.append(self._renumber(self._copies.slot, visual, live))
    for copies, runtime in self._leaving:
      for flower in runtime.visuals():
        for visual in copies.of(flower):
          visuals.append(self._renumber(copies.slot, visual, live))
    for grown in (*self._grown, *self._retiring):
      if grown is not None:
        for visual in grown.runtime.visuals():
          visuals.append(self._renumber(grown.slot, visual, live))
    for key in set(self._identifiers) - live:
      self._released.append(self._identifiers.pop(key))
    return tuple(visuals)

  def _let_go(self, copies: _Copies, primary: tuple[FlowerVisual, ...]) -> None:
    """Wither *copies* where they stand, whatever the primary does from here on."""
    original = copies.find(primary)
    if isinstance(original, LayeredVisual):
      runtime = self._grow().runtime
      runtime.wither_copy(original)
      self._leaving.append((copies, runtime))

  def _renumber(self, slot: int, visual: FlowerVisual, live: set[tuple[int, int]]) -> FlowerVisual:
    key = (slot, visual.identifier)
    live.add(key)
    identifier = self._identifiers.get(key)
    if identifier is None:
      identifier = self._released.pop() if self._released else self._next_identifier
      if identifier == self._next_identifier:
        self._next_identifier += 1
      self._identifiers[key] = identifier
    return replace(visual, identifier=identifier)
