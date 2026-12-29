"""Reading graphics commands back, the way Kitty would.

A flower hangs on an anchor, so where it is drawn is the anchor's cell plus
what the command says: whole cells in `H` and `V`, then pixels in `X` and `Y`.
"""

from __future__ import annotations

import base64
import io
import re
from collections.abc import Callable
from dataclasses import dataclass

from PIL import Image

from flower_cursor.lifecycle import CursorCell


def commands(output: bytes) -> list[tuple[dict[str, str], bytes]]:
  return [
    (dict(item.split("=", 1) for item in parameters.decode().split(",")), payload)
    for parameters, payload in re.findall(rb"\x1b_G([^;]*);(.*?)\x1b\\", output, re.DOTALL)
  ]


def is_anchor(parameters: dict[str, str]) -> bool:
  return parameters.get("f") == "32"


@dataclass(frozen=True)
class Drawn:
  parameters: dict[str, str]
  image: Image.Image
  # The top left corner, in pixels from the window's.
  x: int
  y: int


def drawn(output: bytes, anchor: Callable[[int], CursorCell], cell_size: tuple[int, int]) -> list[Drawn]:
  """Every picture sent and placed in one go, with *anchor* giving each anchor's cell."""
  transfers: list[tuple[dict[str, str], bytes]] = []
  for parameters, payload in commands(output):
    if parameters.get("a") == "T" and not is_anchor(parameters):
      transfers.append((parameters, payload))
    elif "a" not in parameters and transfers:
      transfers[-1] = (transfers[-1][0], transfers[-1][1] + payload)
  result = []
  for parameters, payload in transfers:
    image = Image.open(io.BytesIO(base64.b64decode(payload)))
    image.load()
    cell = anchor(int(parameters["P"]))
    result.append(
      Drawn(
        parameters,
        image,
        (cell.column + int(parameters.get("H", 0))) * cell_size[0] + int(parameters.get("X", 0)),
        (cell.row + int(parameters.get("V", 0))) * cell_size[1] + int(parameters.get("Y", 0)),
      )
    )
  return result
