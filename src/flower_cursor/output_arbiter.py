"""Interleave the child's output with the flower's graphics without breaking either."""

from __future__ import annotations

import time
from collections.abc import Callable

from .vt_framer import Event, VTFramer

# Only our own bookkeeping can wedge; a genuinely slow upload must never be cut
# short, so this is long enough that no real transfer reaches it.
_STUCK_TRANSFER_TIMEOUT = 5.0


class OutputArbiter:
  """Keep renderer writes out of the middle of the child's escape sequences.

  Child bytes are forwarded the moment they arrive; nothing is buffered and
  nothing is ever truncated. A `VTFramer` follows the stream and reports
  whether it currently sits at a sequence boundary; renderer writes are
  admitted only there.
  """

  def __init__(
    self,
    write: Callable[[bytes], object],
    *,
    stuck_transfer_timeout: float = _STUCK_TRANSFER_TIMEOUT,
    clock: Callable[[], float] = time.monotonic,
    on_event: Callable[[Event], object] | None = None,
  ) -> None:
    if stuck_transfer_timeout <= 0:
      raise ValueError("stuck_transfer_timeout must be positive")
    self._write = write
    self._stuck_transfer_timeout = stuck_transfer_timeout
    self._clock = clock
    self._listeners: list[Callable[[Event], object]] = []
    if on_event is not None:
      self._listeners.append(on_event)
    self.on_error: Callable[[Exception], object] | None = None
    self._framer = VTFramer()
    self._transfer_since: float | None = None
    # The child chunk being dispatched, how much of it is already spliced
    # into the outgoing bytes, and those bytes; `follow` adds to them.
    self._chunk: bytes | None = None
    self._spliced = 0
    self._outgoing = bytearray()

  def add_listener(self, listener: Callable[[Event], object]) -> None:
    """Subscribe to the sequences the framer recognizes in the child stream."""
    self._listeners.append(listener)

  @property
  def trail(self) -> tuple[int, int, bool, int, int]:
    """What the child has written so far, as far as the cursor is concerned.

    Characters printed, cursor moves, whether a character came last, lines
    fed, and scrolls.
    """
    framer = self._framer
    return framer.printed, framer.moved, framer.after_character, framer.feeds, framer.scrolls

  @property
  def can_write(self) -> bool:
    return self._framer.at_boundary

  @property
  def recovery_deadline(self) -> float | None:
    """When to give up on an upload we believe is still in flight.

    Only a multipart transfer has a deadline. Sitting part-way through an
    escape sequence has none: the child owes us the rest of it, and writing
    before it arrives would corrupt it however long we wait.
    """
    if self._transfer_since is None:
      return None
    return self._transfer_since + self._stuck_transfer_timeout

  def write(self, data: bytes) -> None:
    """Write runner-owned bytes when the child's stream is at a boundary."""
    if not data:
      return
    if not self.can_write:
      raise RuntimeError("cannot write in the middle of a child escape sequence")
    self._write(data)

  def follow(self, data: bytes) -> bool:
    """Send runner bytes right behind the child sequence being reported.

    Only a listener can do this, while its event is being dispatched. The
    bytes go out in the same write as the child's sequence, so a terminal that
    is handed the child's caret, say, is handed ours back before it can draw a
    frame in between; inside a synchronized update they land in the same
    frame. Returns False when nothing can be placed there (no event is being
    dispatched, or the sequence sits inside an upload), and the caller writes
    the bytes later instead.
    """
    if self._chunk is None or not self._framer.at_boundary:
      return False
    end = self._framer.consumed
    self._outgoing += self._chunk[self._spliced : end]
    self._outgoing += data
    self._spliced = end
    return True

  def feed_child(self, data: bytes) -> None:
    """Forward child bytes immediately, tracking where its sequences end."""
    if not data:
      return
    self._chunk, self._spliced, self._outgoing = data, 0, bytearray()
    try:
      self._framer.feed(data, self._dispatch)
    finally:
      self._chunk = None
    if self._outgoing:
      self._outgoing += data[self._spliced :]
      data = bytes(self._outgoing)
    self._outgoing = bytearray()
    self._write(data)
    self._track_transfer()

  def poll(self, now: float | None = None) -> None:
    """Abandon an upload that never finished, without emitting anything."""
    if self._transfer_since is None:
      return
    current = self._clock() if now is None else now
    if current - self._transfer_since >= self._stuck_transfer_timeout:
      self._framer.reset_graphics_transfer()
      self._transfer_since = None

  def finish_child(self) -> None:
    """Allow cleanup writes once the child has stopped producing output.

    A child that died part-way through a sequence or a character will never
    finish it, so it is ended here rather than left for the terminal to
    misread. CAN aborts anything but a string, which needs its terminator.
    """
    self._framer.reset_graphics_transfer()
    self._transfer_since = None
    if not self._framer.at_boundary:
      cancel = b"\x1b\\" if self._framer.in_string else b"\x18"
      self._framer.feed(cancel)
      # The string may have been one piece of an upload.
      self._framer.reset_graphics_transfer()
      self._write(cancel)

  def _dispatch(self, event: Event) -> None:
    # What the child writes must reach the terminal whatever we make of it.
    for listener in self._listeners:
      try:
        listener(event)
      except Exception as error:  # noqa: BLE001
        if self.on_error is not None:
          self.on_error(error)

  def _track_transfer(self) -> None:
    # Counted from the last bytes seen: a long upload is not a stuck one.
    self._transfer_since = self._clock() if self._framer.in_graphics_transfer else None
