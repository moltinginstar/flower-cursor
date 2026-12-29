import base64

import pytest

from flower_cursor.kitty_graphics import (
  Hang,
  delete_placement,
  delete_range,
  place_image,
  plant_anchor,
  transmit_png,
)

_HANG = Hang(anchor_id=5, columns=-2, rows=-1, x_offset=4, y_offset=8)
_WHERE = b"P=5,Q=1,H=-2,V=-1,X=4,Y=8"


def test_transmit_png_uses_kitty_png_transport() -> None:
  command = transmit_png(b"png-bytes", image_id=7, hang=_HANG)

  assert command.startswith(b"\x1b_Ga=T,f=100,i=7," + _WHERE + b",C=1,z=1,q=2,m=0;")
  assert base64.b64decode(command.split(b";", 1)[1][:-2]) == b"png-bytes"
  assert command.endswith(b"\x1b\\")


def test_transmit_png_chunks_large_payloads() -> None:
  commands: list[bytes] = []
  transmit_png(b"x" * 4096, image_id=3, hang=_HANG, write=commands.append)

  assert len(commands) == 2
  assert b"a=T,f=100,i=3," + _WHERE + b",C=1,z=1,q=2,m=1;" in commands[0]
  assert commands[1].startswith(b"\x1b_Gm=0,q=2;")
  assert all(len(command.split(b";", 1)[1][:-2]) <= 4096 for command in commands)


def test_an_image_is_placed_away_from_its_anchor() -> None:
  command = place_image(image_id=7, placement_id=11, hang=_HANG, z_index=1)
  assert command == b"\x1b_Ga=p,i=7,p=11," + _WHERE + b",C=1,z=1,q=2;\x1b\\"


def test_nothing_is_drawn_at_the_programs_cursor() -> None:
  """An image without an anchor would land wherever the cursor happens to be."""
  with pytest.raises(ValueError, match="hang on"):
    transmit_png(b"png-bytes", image_id=7)
  # Storing one draws nothing, so it needs no place.
  assert b"P=" not in transmit_png(b"png-bytes", image_id=7, place=False)


def test_an_anchor_is_one_clear_pixel_that_leaves_the_cursor_alone() -> None:
  command = plant_anchor(9)
  parameters, payload = command[3:-2].split(b";")
  assert {b"a=T", b"f=32", b"s=1", b"v=1", b"i=9", b"p=1", b"C=1", b"q=2"} <= set(parameters.split(b","))
  assert base64.b64decode(payload) == bytes(4)


def test_a_whole_span_of_images_goes_in_one_command() -> None:
  assert delete_range(100, 199) == b"\x1b_Ga=d,d=R,x=100,y=199,q=2;\x1b\\"


def test_delete_placement_targets_only_the_placement() -> None:
  assert delete_placement(image_id=7, placement_id=11) == b"\x1b_Ga=d,d=i,i=7,p=11,q=2;\x1b\\"


def test_graphics_commands_require_a_deliberate_image_id() -> None:
  """Defaulting to a low id would collide with any other program in the window."""
  for call in (
    lambda: transmit_png(b"png-bytes", hang=_HANG),  # type: ignore[call-arg]
    lambda: place_image(hang=_HANG),  # type: ignore[call-arg]
    lambda: delete_placement(),  # type: ignore[call-arg]
  ):
    with pytest.raises(TypeError, match="image_id"):
      call()
