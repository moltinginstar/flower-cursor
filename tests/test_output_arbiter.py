import base64
import binascii
import io
import re

import pytest
from PIL import Image

from flower_cursor.kitty_graphics import Hang, place_image, transmit_png
from flower_cursor.output_arbiter import OutputArbiter
from flower_cursor.vt_framer import AltScreenChange, CursorVisibility, DeviceStatusQuery

_HANG = Hang(anchor_id=9, columns=0, rows=0)


def _png() -> bytes:
  image = io.BytesIO()
  Image.new("RGBA", (16, 16), (220, 80, 120, 255)).save(image, format="PNG")
  return image.getvalue()


def test_naive_chunk_forwarding_corrupts_a_split_graphics_command() -> None:
  child = transmit_png(_png(), image_id=3, hang=_HANG)
  flower = place_image(image_id=7, placement_id=7, hang=_HANG)
  split = child.index(b";") + 8
  interleaved = child[:split] + flower + child[split:]
  frame = re.search(rb"\x1b_G(.*?)\x1b\\", interleaved, re.DOTALL)
  assert frame is not None

  with pytest.raises((binascii.Error, ValueError)):
    base64.b64decode(frame.group(1).split(b";", 1)[1], validate=True)


def test_split_boundaries_preserve_a_complete_graphics_command() -> None:
  child = transmit_png(_png(), image_id=3, hang=_HANG)

  for split in range(len(child) + 1):
    writes: list[bytes] = []
    arbiter = OutputArbiter(writes.append)
    arbiter.feed_child(child[:split])
    arbiter.feed_child(child[split:])

    assert b"".join(writes) == child


def test_child_output_is_forwarded_immediately_rather_than_buffered() -> None:
  writes: list[bytes] = []
  arbiter = OutputArbiter(writes.append)

  arbiter.feed_child(b"\x1b_Ga=T,f=100;AAAA")

  assert writes == [b"\x1b_Ga=T,f=100;AAAA"]
  assert not arbiter.can_write


@pytest.mark.parametrize(
  "partial",
  [
    b"\x1b[31",  # mid-CSI
    b"\x1b",  # a bare escape
    b"\x1b]52;c;aGVsbG8",  # mid-OSC
    b"\x1bP+q544",  # mid-DCS
    b"\xf0\x9f\x8c",  # mid-UTF-8 character
    b"\x1b_Ga=T,f=100;AAAA",  # mid-APC
  ],
)
def test_writes_are_refused_in_the_middle_of_any_sequence(partial: bytes) -> None:
  writes: list[bytes] = []
  arbiter = OutputArbiter(writes.append)
  arbiter.feed_child(partial)

  assert not arbiter.can_write
  with pytest.raises(RuntimeError, match="middle of a child escape sequence"):
    arbiter.write(b"flower")
  assert writes == [partial]


def test_multipart_transfer_blocks_renderer_output_until_the_final_chunk() -> None:
  child_chunks: list[bytes] = []
  transmit_png(b"x" * 4096, image_id=3, hang=_HANG, write=child_chunks.append)
  assert len(child_chunks) == 2
  writes: list[bytes] = []
  arbiter = OutputArbiter(writes.append)

  arbiter.feed_child(child_chunks[0])
  assert not arbiter.can_write
  with pytest.raises(RuntimeError):
    arbiter.write(b"flower")

  arbiter.feed_child(child_chunks[1][:3])
  arbiter.feed_child(child_chunks[1][3:])

  assert b"".join(writes) == b"".join(child_chunks)
  assert arbiter.can_write


def test_long_multipart_transfers_stream_without_aggregate_buffering() -> None:
  child_chunks: list[bytes] = []
  transmit_png(b"x" * 10000, image_id=3, hang=_HANG, write=child_chunks.append)
  writes: list[bytes] = []
  arbiter = OutputArbiter(writes.append)

  for chunk in child_chunks[:-1]:
    arbiter.feed_child(chunk)

  assert writes == child_chunks[:-1]
  assert not arbiter.can_write
  arbiter.feed_child(child_chunks[-1])
  assert writes == child_chunks
  assert arbiter.can_write


def test_child_queries_and_text_stream_between_multipart_chunks() -> None:
  chunks: list[bytes] = []
  transmit_png(b"x" * 10000, image_id=3, hang=_HANG, write=chunks.append)
  query = b"status\x1b[6n"
  for split in range(len(query) + 1):
    writes: list[bytes] = []
    arbiter = OutputArbiter(writes.append)
    arbiter.feed_child(chunks[0])
    arbiter.feed_child(query[:split])
    arbiter.feed_child(query[split:])
    assert b"".join(writes) == chunks[0] + query
    assert not arbiter.can_write
    for chunk in chunks[1:]:
      arbiter.feed_child(chunk)
    assert b"".join(writes) == chunks[0] + query + b"".join(chunks[1:])
    assert arbiter.can_write


def test_a_slow_transfer_is_never_truncated() -> None:
  now = [0.0]
  writes: list[bytes] = []
  arbiter = OutputArbiter(writes.append, clock=lambda: now[0])
  partial = b"\x1b_Ga=T,f=100;AAAA"
  arbiter.feed_child(partial)

  now[0] = 600.0
  arbiter.poll()

  # The upload is still open, so nothing was invented to close it.
  assert b"".join(writes) == partial


def test_an_unfinished_upload_is_abandoned_silently_after_the_timeout() -> None:
  now = [0.0]
  writes: list[bytes] = []
  arbiter = OutputArbiter(writes.append, stuck_transfer_timeout=5.0, clock=lambda: now[0])
  chunk = b"\x1b_Ga=T,f=100,m=1;AAAA\x1b\\"
  arbiter.feed_child(chunk)

  assert arbiter.recovery_deadline == pytest.approx(5.0)
  assert not arbiter.can_write
  now[0] = 5.0
  arbiter.poll()

  assert arbiter.can_write
  assert writes == [chunk]


def test_an_incomplete_sequence_has_no_recovery_deadline() -> None:
  arbiter = OutputArbiter(lambda data: None)
  arbiter.feed_child(b"\x1b[31")

  # Nothing but the rest of the sequence can make this writable.
  assert arbiter.recovery_deadline is None
  arbiter.poll()
  assert not arbiter.can_write


@pytest.mark.parametrize(
  ("unfinished", "ending"),
  [
    (b"\x1b[31", b"\x18"),
    (b"\xe2\x82", b"\x18"),
    (b"\x1b]0;title", b"\x1b\\"),
    (b"\x1b]0;title\x1b", b"\x1b\\"),
    (b"\x1b_Gi=1,m=1;AAAA", b"\x1b\\"),
  ],
)
def test_finish_child_ends_what_the_child_never_completed(unfinished: bytes, ending: bytes) -> None:
  writes: list[bytes] = []
  arbiter = OutputArbiter(writes.append)
  arbiter.feed_child(unfinished)

  arbiter.finish_child()

  assert writes == [unfinished, ending]
  assert arbiter.can_write
  arbiter.write(b"after")


def test_finish_child_writes_nothing_when_the_stream_is_already_clean() -> None:
  writes: list[bytes] = []
  arbiter = OutputArbiter(writes.append)
  arbiter.feed_child(b"done\r\n")

  arbiter.finish_child()

  assert writes == [b"done\r\n"]


def test_stream_events_reach_the_runtime() -> None:
  events: list[object] = []
  arbiter = OutputArbiter(lambda data: None, on_event=events.append)

  arbiter.feed_child(b"\x1b[?1049h\x1b[6n")

  assert events == [
    AltScreenChange(active=True, saves_cursor=True),
    DeviceStatusQuery(parameter=6, private=False),
  ]


_HERDR_FRAME_END = b"\x1b[3;36H\x1b[?25h\x1b[?2026l\x1b[3;36H\x1b[?25h"


def _hide_behind_shows(arbiter: OutputArbiter, answers: list[bool]):
  def listener(event: object) -> None:
    if isinstance(event, CursorVisibility) and event.visible:
      answers.append(arbiter.follow(b"\x1b[?25l"))

  return listener


def test_bytes_that_follow_a_sequence_go_out_in_the_same_write() -> None:
  writes: list[bytes] = []
  answers: list[bool] = []
  arbiter = OutputArbiter(writes.append)
  arbiter.add_listener(_hide_behind_shows(arbiter, answers))

  arbiter.feed_child(b"\x1b[?2026h" + _HERDR_FRAME_END)

  # Inside the synchronized update the caret is hidden again before the
  # frame is presented; after it, the hide still shares the show's write.
  assert answers == [True, True]
  assert writes == [b"\x1b[?2026h\x1b[3;36H\x1b[?25h\x1b[?25l\x1b[?2026l\x1b[3;36H\x1b[?25h\x1b[?25l"]


def test_a_sequence_split_across_reads_is_followed_where_it_ends() -> None:
  writes: list[bytes] = []
  answers: list[bool] = []
  arbiter = OutputArbiter(writes.append)
  arbiter.add_listener(_hide_behind_shows(arbiter, answers))

  arbiter.feed_child(b"x\x1b[?2")
  arbiter.feed_child(b"5hy")

  assert answers == [True]
  assert writes == [b"x\x1b[?2", b"5h\x1b[?25ly"]


def test_nothing_can_follow_outside_a_dispatch() -> None:
  writes: list[bytes] = []
  arbiter = OutputArbiter(writes.append)
  arbiter.feed_child(b"\x1b[?25h")

  assert arbiter.follow(b"\x1b[?25l") is False
  assert writes == [b"\x1b[?25h"]


def test_nothing_follows_a_sequence_inside_an_upload() -> None:
  writes: list[bytes] = []
  answers: list[bool] = []
  arbiter = OutputArbiter(writes.append)
  arbiter.add_listener(_hide_behind_shows(arbiter, answers))
  chunks: list[bytes] = []
  transmit_png(b"x" * 4096, image_id=3, hang=_HANG, write=chunks.append)
  first = chunks[0]

  arbiter.feed_child(first + b"\x1b[?25h")

  assert answers == [False]
  assert writes == [first + b"\x1b[?25h"]
