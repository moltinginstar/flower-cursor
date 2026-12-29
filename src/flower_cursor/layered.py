"""A flower built from separately rendered Blender layers, petal by petal."""

from __future__ import annotations

import copy
import math
import random
import threading
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from .bee import DEFAULT_INTERVAL, BeePose, IdleBee, NoBee
from .bee_art import BeeCompositor
from .compositor import DOWNSCALE, blend_samples
from .easing import require_duration, smoothstep
from .garden import Garden, Species
from .geometry import FlowerLayout, ViewportGeometry
from .lifecycle import CursorCell, FlowerInstance
from .pose_library import PoseAsset, PoseLibrary, manifest_data
from .runtime import DEFAULT_ANIMATION_SPEED, FlowerVisual
from .shedding import PetalFlight, SheddingFlower, petal_decay, petal_displacement
from .species import metadata_from_manifest

# One authored pose and how much of it a blend uses.
type Samples = tuple[tuple[PoseAsset, float], ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class LayeredVisual(FlowerVisual):
  flower: SheddingFlower
  # What it grew as, which says whose artwork draws it. None for a visual
  # built by hand, which the compositor it is handed draws as its own.
  species: Species | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class BeeVisual(FlowerVisual):
  bee: BeePose


# A shed petal, captured once at the instant it detached and then only moved:
# re-blending it every frame would re-derive pixels that cannot change.
@dataclass(frozen=True, slots=True)
class _CapturedPetal:
  image: Image.Image
  center: tuple[float, float]
  velocity: tuple[float, float, float]


# A layer's pixels and where their top-left corner sits on the canvas. Layers
# are kept cropped to what they draw, so every one carries its own offset.
@dataclass(frozen=True, slots=True)
class _Placed:
  image: Image.Image
  offset: tuple[int, int]


# Bicubic sampling reads two pixels either side of a point and clamps at the
# image's edge, so a crop needs two transparent pixels around its content for
# every sample taken from it to match one taken from the whole canvas.
_BICUBIC_REACH = 2

# Petals are identified per flower, so the owning flower's identifier is part
# of the key: two flowers shed a petal numbered 1 apiece.
type _FlightKey = tuple[int, int]


class LayeredRuntime:
  def __init__(
    self,
    manifest: Path,
    *,
    bee_rng: random.Random | None = None,
    bee: bool = True,
    bee_interval: float = DEFAULT_INTERVAL,
    species: str | None = None,
    garden: Garden | None = None,
  ) -> None:
    # Without a garden the window grows the one flower it was given, which
    # is every caller's case but a window's own under `cycle` or `random`.
    self.garden = Garden.single(manifest, species) if garden is None else garden
    # The first flower stands for all of them wherever something has to be
    # known before one buds: the layout, and the bee's landing bounds. The
    # bundled flowers share their root anchor, so the layout is theirs too.
    self.metadata = self.garden.first.metadata
    self.pose_library = self.garden.first.pose_library
    self.flowers: list[SheddingFlower] = []
    self.active: SheddingFlower | None = None
    # Each flower's species, by identifier: it keeps what it budded as.
    self._species: dict[int, Species] = {}
    # Where in its cell each flower was planted, which it keeps for life.
    self._anchors: dict[int, float] = {}
    # How often the text had scrolled when the caret was last on each flower.
    self._scrolled: dict[int, int] = {}
    self._next_identifier = 1
    self.bee = (IdleBee if bee else NoBee)(bee_rng, interval=bee_interval)
    self._bee_identifier = 0
    self._bee_flower: SheddingFlower | None = None
    self._viewport: ViewportGeometry | None = None
    self._layout = FlowerLayout(self.pose_library.root_anchor)

  def species_of(self, flower: SheddingFlower) -> Species:
    return self._species[flower.flower.identifier]

  def set_geometry(self, viewport: ViewportGeometry | None, layout: FlowerLayout) -> None:
    self._viewport = viewport
    self._layout = layout
    width, height = layout.size(viewport.cell_size) if viewport is not None else (0, 0)
    self.bee.set_geometry(viewport, (max(1, round(width * 0.20 * 1.75)), max(1, round(height * 0.20 * 1.75))))
    # The bee lands on the flower under the caret, so it rests the way
    # that flower's species lets it.
    metadata = self.metadata if self.active is None else self.species_of(self.active).metadata
    support = metadata.landing_support_bounds
    if viewport is None or support is None:
      self.bee.set_landing_support_bounds(None)
    else:
      x_bounds = (support[0][0] * width, support[0][1] * width)
      y_bounds = (support[1][0] * height, support[1][1] * height)
      self.bee.set_landing_support_bounds((x_bounds, y_bounds))

  def _planted_at(self, flower: SheddingFlower, cell: CursorCell, cell_anchor: float) -> bool:
    return flower.flower.cell == cell and self._anchors[flower.flower.identifier] == cell_anchor

  def withering_at(self, cell: CursorCell, cell_anchor: float, scrolled: int) -> SheddingFlower | None:
    """The flower the cursor left at this very spot, if it can still recover.

    Once the text has scrolled, the flower is somewhere else, whatever the
    cell it budded in is called.
    """
    for flower in self.flowers:
      here = self._planted_at(flower, cell, cell_anchor) and self._scrolled[flower.flower.identifier] == scrolled
      if here and not flower.flower.dead:
        return flower
    return None

  def move_to(self, cell: CursorCell, cell_anchor: float = 0.0, scrolled: int = 0) -> None:
    """Stand the cursor in *cell*, *cell_anchor* of the way across it.

    *scrolled* counts the times the text under it has scrolled so far.

    Crossing the cell is a move like any other, so a program picking another
    cursor shape where it stands (see `cursor_shape`) withers one flower and
    buds the next.
    """
    if self.active is not None and self._planted_at(self.active, cell, cell_anchor):
      self._scrolled[self.active.flower.identifier] = scrolled
      return
    self.bee.move_to(cell, cell_anchor)
    if self.active is not None:
      self.active.begin_withering()
    returning = self.withering_at(cell, cell_anchor, scrolled)
    if returning is None:
      species = self.garden.bloom()
      returning = SheddingFlower(
        FlowerInstance.bud(self._next_identifier, cell),
        wall_time_idle=True,
        group_count=len(species.metadata.shedding_groups),
        shedding_order=species.metadata.shedding_order,
      )
      self._species[self._next_identifier] = species
      self._anchors[self._next_identifier] = cell_anchor
      self._scrolled[self._next_identifier] = scrolled
      self._next_identifier += 1
      self.flowers.append(returning)
    else:
      returning.restore()
    self.active = returning

  def wither_copy(self, visual: LayeredVisual) -> None:
    """Take in a copy of the flower in *visual*, only to let it wither."""
    flower = copy.deepcopy(visual.flower)
    identifier = flower.flower.identifier
    self._species[identifier] = self.garden.first if visual.species is None else visual.species
    self._anchors[identifier] = visual.cell_anchor
    self._scrolled[identifier] = 0
    self._next_identifier = max(self._next_identifier, identifier + 1)
    self.flowers.append(flower)
    flower.begin_withering()

  def reset(self) -> None:
    self.flowers.clear()
    self._species.clear()
    self._anchors.clear()
    self._scrolled.clear()
    self.active = None
    self.bee.reset()
    self._bee_flower = None

  @property
  def animating(self) -> bool:
    """Whether anything is still on screen and moving."""
    return bool(self.flowers) or self.bee.visible

  def begin_withering(self) -> None:
    """Send every flower away the way moving the caret off a cell does.

    Nothing replaces them: the caret is gone rather than moved, so the
    flowers wither, `update` empties the list as each one finishes, and the
    pane is left with nothing to draw. The bee flies off the way it does
    when the caret moves out from under it, which takes longer than the
    withering does; `animating` covers both, so the pane keeps drawing
    until the last of it has gone.
    """
    for flower in self.flowers:
      flower.begin_withering()
    # `move_to` returns early when the active flower already owns the cell,
    # so leaving a finished flower active would stop the pane ever
    # sprouting again once it is focused back.
    self.active = None
    # `_bee_flower` is what keeps the bee drawn, and only the bee's own
    # image is composited from it, so the flower it was visiting can go on
    # withering underneath while the bee leaves. `update` clears it once
    # the bee is off the screen.
    self.bee.leave()

  def update(self, duration: float) -> None:
    require_duration(duration)
    for flower in self.flowers:
      flower.update(duration * DEFAULT_ANIMATION_SPEED, wall_duration=duration)
    self.flowers[:] = [f for f in self.flowers if not f.finished]
    # The bee's flower may have finished withering while the bee leaves,
    # and still needs its species to be drawn under the bee.
    keep = {f.flower.identifier for f in self.flowers}
    if self._bee_flower is not None:
      keep.add(self._bee_flower.flower.identifier)
    self._species = {k: v for k, v in self._species.items() if k in keep}
    self._anchors = {k: v for k, v in self._anchors.items() if k in keep}
    self._scrolled = {k: v for k, v in self._scrolled.items() if k in keep}
    generation = self.bee.generation
    head = None
    if self.active is not None and self._viewport is not None:
      species = self.species_of(self.active)
      samples = species.pose_library.sample_animated(self.active.pose)
      local_head = (
        sum(species.heads[a.name][0] * w for a, w in samples),
        sum(species.heads[a.name][1] * w for a, w in samples),
      )
      flower = self.active.flower
      head = self._layout.point(flower.cell, self._viewport.cell_size, local_head, self._anchors[flower.identifier])
    self.bee.update(duration, head)
    if self.bee.generation != generation:
      self._bee_identifier = self._next_identifier
      self._next_identifier += 1
      self._bee_flower = self.active
    if not self.bee.visible:
      self._bee_flower = None

  def visuals(self) -> tuple[FlowerVisual, ...]:
    visuals: list[FlowerVisual] = []
    for flower in self.flowers:
      species = self.species_of(flower)
      samples = species.pose_library.sample_animated(flower.pose)
      visuals.append(
        LayeredVisual(
          flower.flower.identifier,
          flower.flower.cell,
          flower.pose,
          samples[0][0],
          samples,
          cell_anchor=self._anchors[flower.flower.identifier],
          live=flower is self.active,
          flower=flower,
          species=species,
        )
      )
    if self.bee.cell is not None and self._bee_flower is not None:
      pose = self._bee_flower.pose
      samples = self.species_of(self._bee_flower).pose_library.sample_animated(pose)
      visuals.append(
        BeeVisual(
          self._bee_identifier,
          self.bee.cell,
          pose,
          samples[0][0],
          samples,
          bee=self.bee.pose,
        )
      )
    return tuple(visuals)


class _Layers(dict[tuple[Path, str], Image.Image]):
  """One species' layers, decoded and scaled for one size of flower."""


class ArtworkCache:
  """One species' scaled layers, shared by every compositor that draws it.

  Zooming the font asks for a new size, so a size is held only while some
  compositor draws at it, plus the last one asked for: a window opened
  right after the previous one closed finds its artwork still there.
  """

  def __init__(self) -> None:
    self._sizes: weakref.WeakValueDictionary[tuple[int, int], _Layers] = weakref.WeakValueDictionary()
    self._latest: _Layers | None = None
    self._lock = threading.Lock()

  def at(self, size: tuple[int, int]) -> _Layers:
    with self._lock:
      layers = self._sizes.get(size)
      if layers is None:
        layers = self._sizes[size] = _Layers()
      self._latest = layers
      return layers


class LayeredCompositor:
  """Draws a flower from its layers, at the size it is shown.

  Every layer is scaled once, when it is first needed at a size, and all
  the blending, wilting and falling happens on pixels that reach the
  screen as they are.
  """

  def __init__(
    self,
    manifest: Path,
    size: int = 256,
    *,
    species: str | None = None,
    artwork: ArtworkCache | None = None,
  ) -> None:
    data = manifest_data(manifest)
    self.metadata = metadata_from_manifest(data, selected_species=species)
    self.library = PoseLibrary.from_manifest(manifest)
    self.records = {p["name"]: p for p in data["poses"]}
    self.directory = manifest.parent
    self.right = data["projection_right"]
    self.down = data["projection_down"]
    self.size = size
    # A manifest without crops, or a compositor drawing at another size
    # than the crops were measured on, keeps every layer whole.
    crops = data.get("crops", {"canvas": None, "layers": {}})
    self._crops: dict[str, tuple[int, int, int, int]] = (
      {layer: tuple(box) for layer, box in crops["layers"].items()} if crops["canvas"] == [size, size] else {}
    )
    self._flights: dict[_FlightKey, _CapturedPetal | None] = {}
    # Scaled layers never change once made, so compositors drawing the same
    # flower at the same size share them: the renderer keeps one set per
    # species rather than one per window.
    self._artwork = ArtworkCache() if artwork is None else artwork
    self._width = self._height = size
    self._layers = self._artwork.at((size, size))
    self._bee = BeeCompositor()

  @property
  def canvas_scale(self) -> int:
    """How many times the cells' own size the flower's image is."""
    return 2

  def _draw_at(self, size: tuple[int, int]) -> None:
    if size == (self._width, self._height):
      return
    across, down = size[0] / self._width, size[1] / self._height
    self._width, self._height = size
    self._layers = self._artwork.at(size)
    # Petals already falling were captured at the old size.
    for key, petal in self._flights.items():
      if petal is not None:
        width, height = petal.image.size
        image = petal.image.resize(
          (max(1, round(width * across)), max(1, round(height * down))), Image.Resampling.BICUBIC
        )
        self._flights[key] = _CapturedPetal(image, (petal.center[0] * across, petal.center[1] * down), petal.velocity)

  def _window(self, layer: str) -> tuple[int, int, int, int]:
    """The part of the canvas this layer's images are kept for."""
    crop = self._crops.get(layer)
    if crop is None:
      return (0, 0, self._width, self._height)
    left, top, right, bottom = crop
    across, down = self._width / self.size, self._height / self.size
    reach = _BICUBIC_REACH
    return (
      max(0, math.floor(left * across) - reach),
      max(0, math.floor(top * down) - reach),
      min(self._width, math.ceil(right * across) + reach),
      min(self._height, math.ceil(bottom * down) + reach),
    )

  def _image(self, path: Path, layer: str) -> Image.Image:
    key = (path, layer)
    cached = self._layers.get(key)
    if cached is None:
      with Image.open(path) as image:
        result = image.convert("RGBa")
      crop = self._crops.get(layer)
      if crop is not None:
        # A crop that misses content would clip the flower without a
        # word, so assets that disagree with their manifest are refused.
        bounds = result.getchannel(3).getbbox()
        if result.size != (self.size, self.size) or (
          bounds is not None
          and not (crop[0] <= bounds[0] and crop[1] <= bounds[1] and bounds[2] <= crop[2] and bounds[3] <= crop[3])
        ):
          raise ValueError(
            f"{path.name} does not fit its {layer!r} crop {list(crop)}; "
            "re-run tools/prepare_layered_assets.py --crops-only"
          )
      if result.size != (self._width, self._height):
        result = result.resize((self._width, self._height), DOWNSCALE)
      cached = self._layers[key] = result if crop is None else result.crop(self._window(layer))
    return cached

  def _blend(self, samples: Samples, layer: str) -> _Placed:
    image = blend_samples(
      samples,
      lambda asset: self._image(self.directory / self.records[asset.name]["layers"][layer], layer),
    )
    left, top, _, _ = self._window(layer)
    return _Placed(image, (left, top))

  def _whole(self, layer: _Placed) -> Image.Image:
    """The layer on a canvas of its own, for the one blend that needs one."""
    if layer.image.size == (self._width, self._height):
      return layer.image
    canvas = Image.new("RGBa", (self._width, self._height))
    canvas.paste(layer.image, layer.offset)
    return canvas

  def _vector(self, samples: Samples, key: str, layer: str | None = None):
    values = [(self.records[a.name][key], w) for a, w in samples]
    if layer is not None:
      values = [(v[layer], w) for v, w in values]
    return tuple(sum(value[i] * weight for value, weight in values) for i in range(len(values[0][0])))

  def _scale(self, layer: _Placed, anchor, amount: float) -> _Placed | None:
    """The layer shrunk toward `anchor`, or None if nothing of it is left.

    Only the patch the shrunk content covers is drawn, and it is placed
    where that content lands, which need not be inside the layer's own
    crop: the anchor can lie outside it.
    """
    if amount <= 0.001:
      return None
    if abs(amount - 1) < 1e-6:
      return layer
    image = layer.image
    found = image.getchannel(3).getbbox()
    if found is None:
      return None
    dx, dy = layer.offset
    bounds = (found[0] + dx, found[1] + dy, found[2] + dx, found[3] + dy)
    x, y = anchor[0] * self._width, anchor[1] * self._height
    left = max(0, math.floor(x + (bounds[0] - x) * amount) - 2)
    top = max(0, math.floor(y + (bounds[1] - y) * amount) - 2)
    right = min(self._width, math.ceil(x + (bounds[2] - x) * amount) + 2)
    bottom = min(self._height, math.ceil(y + (bounds[3] - y) * amount) + 2)
    if right <= left or bottom <= top:
      return None
    inverse = 1 / amount
    patch = image.transform(
      (right - left, bottom - top),
      Image.Transform.AFFINE,
      (inverse, 0, (left - x) * inverse + x - dx, 0, inverse, (top - y) * inverse + y - dy),
      Image.Resampling.BICUBIC,
    )
    return _Placed(patch, (left, top))

  def _capture(self, flight: PetalFlight) -> _CapturedPetal | None:
    samples = self.library.sample_animated(flight.pose)
    previous = self.library.sample_animated(flight.previous_pose)
    layer = self.metadata.shedding_groups[flight.index].layer
    scaled = self._scale(self._blend(samples, layer), self._vector(samples, "head"), flight.growth)
    if scaled is None:
      return None
    image = scaled.image
    bounds = image.getchannel(3).getbbox()
    if bounds is None:
      return None
    centers = []
    for state in (samples, previous):
      head = self._vector(state, "world_head")
      center = self._vector(state, "centers", layer)
      centers.append(tuple(h + (c - h) * flight.growth for h, c in zip(head, center)))
    velocity = tuple((a - b) / flight.sample_duration for a, b in zip(*centers))
    dx, dy = scaled.offset
    center = ((bounds[0] + bounds[2]) / 2 + dx, (bounds[1] + bounds[3]) / 2 + dy)
    return _CapturedPetal(image.crop(bounds), center, velocity)

  def _draw_flight(self, canvas: Image.Image, owner: int, flight: PetalFlight) -> None:
    key = (owner, flight.identifier)
    if key not in self._flights:
      self._flights[key] = self._capture(flight)
    captured = self._flights[key]
    decay = petal_decay(flight.age)
    if captured is None or decay >= 1:
      return
    image, center, velocity = captured.image, captured.center, captured.velocity
    brown = Image.new("RGBA", image.size, (80, 48, 28, 255))
    brown.putalpha(image.getchannel(3))
    image = Image.blend(image, brown.convert("RGBa"), decay)
    cosine = math.cos(flight.age * 5)
    width = image.width * (1 - decay) * math.sqrt(cosine * cosine + 0.04 * (1 - cosine * cosine))
    height = image.height * (1 - decay)
    if min(width, height) < 0.3:
      return
    # Squash, flip, spin and position in one resample, straight onto the
    # pixels that are shown, so a slow petal glides instead of stepping.
    angle = flight.age * 0.8 * math.sin(flight.index)
    cos, sin = math.cos(angle), math.sin(angle)
    across = math.copysign(width / image.width, cosine)
    down = height / image.height
    displacement = petal_displacement(flight.index, flight.age, velocity)
    x = center[0] + self._width * sum(a * b for a, b in zip(self.right, displacement))
    y = center[1] + self._height * sum(a * b for a, b in zip(self.down, displacement))
    reach_x = (abs(cos) * width + abs(sin) * height) / 2 + 1
    reach_y = (abs(sin) * width + abs(cos) * height) / 2 + 1
    left, top = max(0, math.floor(x - reach_x)), max(0, math.floor(y - reach_y))
    right, bottom = min(self._width, math.ceil(x + reach_x)), min(self._height, math.ceil(y + reach_y))
    if right <= left or bottom <= top:
      return
    a, b, c, d = cos / across, -sin / across, sin / down, cos / down
    dx, dy = left - x, top - y
    patch = image.transform(
      (right - left, bottom - top),
      Image.Transform.AFFINE,
      (a, b, a * dx + b * dy + image.width / 2, c, d, c * dx + d * dy + image.height / 2),
      Image.Resampling.BICUBIC,
    )
    canvas.alpha_composite(patch.convert("RGBA"), (left, top))

  def frame(self, visual: FlowerVisual, duration: float = 1 / 60, size: tuple[int, int] | None = None) -> Image.Image:
    """The visual's pixels, a flower's at *size* or else as it was authored."""
    if isinstance(visual, BeeVisual):
      return self._bee.frame(visual.bee)
    if not isinstance(visual, LayeredVisual):
      raise TypeError("layered compositor requires a layered visual")
    self._draw_at((self.size, self.size) if size is None else size)
    canvas = Image.new("RGBA", (self._width, self._height))
    samples = visual.samples
    flower = visual.flower
    intact = min(flower.head.value, *(p.value for p in flower.petals))
    if not flower.flower.dead and intact >= 0.9999:
      complete = self._blend(samples, "complete")
      canvas.paste(complete.image.convert("RGBA"), complete.offset)
    elif not flower.flower.dead:
      body = self._blend(samples, "body")
      canvas.alpha_composite(body.image.convert("RGBA"), body.offset)
      head = self._vector(samples, "head")
      layers = [("head", flower.head.value)]
      layers.extend((group.layer, petal.value) for group, petal in zip(self.metadata.shedding_groups, flower.petals))
      layers.sort(
        key=lambda item: sum(self.records[a.name]["depths"][item[0]] * w for a, w in samples),
        reverse=True,
      )
      for layer, amount in layers:
        if amount <= 0.001:
          continue
        scaled = self._scale(self._blend(samples, layer), head, amount)
        if scaled is not None:
          canvas.alpha_composite(scaled.image.convert("RGBA"), scaled.offset)
      if intact > 0.9:
        blend = smoothstep((intact - 0.9) / 0.1)
        canvas = Image.blend(canvas.convert("RGBa"), self._whole(self._blend(samples, "complete")), blend).convert(
          "RGBA"
        )
    for flight in flower.flights:
      self._draw_flight(canvas, visual.identifier, flight)
    self._retire_landed_petals(visual.identifier, {f.identifier for f in flower.flights})
    return canvas

  def _retire_landed_petals(self, owner: int, in_flight: set[int]) -> None:
    """Drop this flower's petals that have finished falling.

    `retain` cannot do it: a flower that is still on screen keeps its
    identifier, so nothing there says which of its petals have landed.
    """
    self._flights = {key: captured for key, captured in self._flights.items() if key[0] != owner or key[1] in in_flight}

  def retain(self, identifiers: set[int]) -> None:
    """Drop every petal belonging to a flower that is no longer drawn."""
    self._flights = {k: v for k, v in self._flights.items() if k[0] in identifiers}


class GardenCompositor:
  """Draw every flower with its own species' artwork.

  One `LayeredCompositor` per species, built the first time a flower of it
  is drawn, so a window growing one flower holds exactly what it did before
  and a window under `cycle` holds the species it has actually shown. The
  bee is the same whatever it visits, and the first species' compositor
  draws it.
  """

  def __init__(
    self,
    first: Species,
    size: int = 256,
    *,
    artwork: Callable[[Path, str | None], ArtworkCache] | None = None,
  ) -> None:
    self._size = size
    self._artwork = artwork
    self._first = first
    self._compositors: dict[Species, LayeredCompositor] = {}
    self._compositor(first)

  def _compositor(self, species: Species) -> LayeredCompositor:
    compositor = self._compositors.get(species)
    if compositor is None:
      compositor = LayeredCompositor(
        species.manifest,
        self._size,
        species=species.name,
        artwork=None if self._artwork is None else self._artwork(species.manifest, species.name),
      )
      self._compositors[species] = compositor
    return compositor

  @property
  def canvas_scale(self) -> int:
    return self._compositors[self._first].canvas_scale

  def frame(self, visual: FlowerVisual, duration: float = 1 / 60, size: tuple[int, int] | None = None) -> Image.Image:
    species = visual.species if isinstance(visual, LayeredVisual) else None
    return self._compositor(self._first if species is None else species).frame(visual, duration, size)

  def retain(self, identifiers: set[int]) -> None:
    for compositor in self._compositors.values():
      compositor.retain(identifiers)
