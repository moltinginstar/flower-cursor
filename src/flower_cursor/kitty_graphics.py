"""Helpers for rendering the flower as Kitty foreground graphics.

Image ids are a namespace shared with every other program drawing into the same
window, and the protocol gives no way to ask which ids are free, so callers must
choose one deliberately; there is no default. Placement ids need no such care:
the protocol identifies a placement by the (image id, placement id) pair.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass

_ESC = b"\x1b"
_ST = _ESC + b"\\"
_MAX_ENCODED_CHUNK = 4096
MAX_IMAGE_ID = 2**32 - 1
_MAX_ID = MAX_IMAGE_ID


# The only placement an anchor's image ever has.
_ANCHOR_PLACEMENT = 1


@dataclass(frozen=True, slots=True)
class Hang:
  """Where an image hangs: so many cells from an anchor, plus a few pixels.

  Kitty moves the image with the anchor, so an image placed this way needs
  no cursor to be put anywhere and follows the text it was placed on.
  """

  anchor_id: int
  columns: int
  rows: int
  x_offset: int = 0
  y_offset: int = 0

  @property
  def parameters(self) -> str:
    return (
      f",P={self.anchor_id},Q={_ANCHOR_PLACEMENT},H={self.columns},V={self.rows},X={self.x_offset},Y={self.y_offset}"
    )


def plant_anchor(image_id: int) -> bytes:
  """Put an invisible pixel at the cursor, for images to hang on."""
  _validate_id("image_id", image_id)
  return _graphics_command(f"a=T,f=32,s=1,v=1,i={image_id},p={_ANCHOR_PLACEMENT},C=1,q=2", b"AAAAAA==")


def delete_range(first: int, last: int) -> bytes:
  """Delete every image in a span of ids from the screen that is showing."""
  _validate_id("first", first)
  _validate_id("last", last)
  return _graphics_command(f"a=d,d=R,x={first},y={last},q=2")


def _graphics_command(parameters: str, encoded_payload: bytes = b"") -> bytes:
  return _ESC + b"_G" + parameters.encode("ascii") + b";" + encoded_payload + _ST


def _validate_id(name: str, value: int) -> None:
  if not 1 <= value <= _MAX_ID:
    raise ValueError(f"{name} must be between 1 and {_MAX_ID}")


def transmit_png(
  png: bytes,
  *,
  image_id: int,
  placement_id: int | None = None,
  hang: Hang | None = None,
  z_index: int = 1,
  place: bool = True,
  write: Callable[[bytes], object] | None = None,
) -> bytes:
  """Transmit PNG data to Kitty in protocol-sized base64 chunks.

  With *place* false the data is stored but nothing is drawn, which is how one
  image is shared by many placements.
  """
  _validate_id("image_id", image_id)
  if placement_id is not None:
    _validate_id("placement_id", placement_id)
  if place and hang is None:
    raise ValueError("a placed image needs something to hang on")
  if not png:
    raise ValueError("png must not be empty")

  encoded = base64.b64encode(png)
  commands: list[bytes] = []
  for offset in range(0, len(encoded), _MAX_ENCODED_CHUNK):
    chunk = encoded[offset : offset + _MAX_ENCODED_CHUNK]
    more = offset + len(chunk) < len(encoded)
    if offset == 0:
      placement = f",p={placement_id}" if placement_id is not None else ""
      where = f"{hang.parameters},C=1,z={z_index}" if place and hang is not None else ""
      parameters = f"a={'T' if place else 't'},f=100,i={image_id}{placement}{where},q=2,m={int(more)}"
    else:
      parameters = f"m={int(more)},q=2"
    command = _graphics_command(parameters, chunk)
    commands.append(command)
    if write is not None:
      write(command)
  return b"".join(commands)


def place_image(
  *,
  image_id: int,
  placement_id: int = 1,
  hang: Hang,
  z_index: int = 1,
  write: Callable[[bytes], object] | None = None,
) -> bytes:
  """Place a transmitted image, or move the placement it already has."""
  _validate_id("image_id", image_id)
  _validate_id("placement_id", placement_id)
  command = _graphics_command(f"a=p,i={image_id},p={placement_id}{hang.parameters},C=1,z={z_index},q=2")
  if write is not None:
    write(command)
  return command


def delete_placement(
  *,
  image_id: int,
  placement_id: int = 1,
  write: Callable[[bytes], object] | None = None,
) -> bytes:
  """Delete one flower placement, keeping the image for its other placements."""
  _validate_id("image_id", image_id)
  _validate_id("placement_id", placement_id)
  command = _graphics_command(f"a=d,d=i,i={image_id},p={placement_id},q=2")
  if write is not None:
    write(command)
  return command


def delete_image(*, image_id: int, write: Callable[[bytes], object] | None = None) -> bytes:
  """Delete an image and every placement of it in one command.

  It names no placement: Kitty then frees an image that has lost all of its
  own, as one does when the anchor it hung on scrolled out of the scrollback.
  Asked to free the image along with a placement that is gone, it keeps it.
  """
  _validate_id("image_id", image_id)
  command = _graphics_command(f"a=d,d=I,i={image_id},q=2")
  if write is not None:
    write(command)
  return command
