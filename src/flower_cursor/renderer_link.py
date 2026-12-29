"""A window's connection to the renderer that draws for it.

The window must never wait for a drawing. Finding or starting a renderer
happens on a thread, and once there is one, everything goes through a
non-blocking socket: the window says what has happened, asks for one frame at a
time, and collects it when it is ready. A renderer that dies or stops answering
is a lost connection. The window then shows the terminal's own cursor, and this
goes on trying to get a renderer back.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import wire
from .drawing import Recipe
from .shared import RendererRefused, connect

# How long a frame may take before its renderer is given up on. Far longer than
# any frame, because the first ones also decode the artwork.
_FRAME_PATIENCE = 5.0
_FIRST_RETRY = 1.0
_LONGEST_RETRY = 60.0
# A renderer that has lasted this long was not the trouble.
_STEADY = 30.0
_READ = 1 << 18


@dataclass(frozen=True, slots=True)
class Frame:
  """What to write to the terminal, and what stands on it afterwards."""

  data: bytes
  shown: bool
  # Which screen it was drawn for; see `RendererLink.request`.
  screen: int


class RendererLink:
  """One window's side of the conversation with its renderer."""

  def __init__(
    self,
    recipe: Recipe,
    *,
    directory: Path | None,
    report: Callable[[str], None],
    connector: Callable[..., tuple[socket.socket, dict] | None] = connect,
    clock: Callable[[], float] = time.monotonic,
  ) -> None:
    self._recipe = recipe
    self._directory = directory
    self._report = report
    self._connector = connector
    self._clock = clock
    self._socket: socket.socket | None = None
    self._decoder = wire.Decoder()
    self._unsent = bytearray()
    self._events: list[list] = []
    self._frame: Frame | None = None
    self._asked_at: float | None = None
    self._asked_screen = 0
    self._wants = False
    self._connected_at = 0.0
    self._retry_at: float | None = None
    self._retry_wait = _FIRST_RETRY
    self._complained = False
    self._closed = False
    self._given_up = False
    # The thread's result, and a pipe to say that there is one.
    self._outcome: tuple[socket.socket, dict] | Exception | None = None
    self._connecting: threading.Thread | None = None
    self._wake_read, self._wake_write = os.pipe()
    os.set_blocking(self._wake_read, False)
    self.image_ids: tuple[int, int] = (1, 1)
    self.anchor_ids: tuple[int, int] = (1, 1)

  @property
  def connected(self) -> bool:
    return self._socket is not None

  @property
  def ready(self) -> bool:
    """Whether it can be asked for a frame now."""
    return self.connected and self._asked_at is None and self._frame is None

  @property
  def unfinished(self) -> bool:
    """Whether there is news to pass on, or something still leaving the screen."""
    return bool(self._events) or self._wants

  def start(self) -> None:
    self._retry_at = None
    self._connecting = threading.Thread(target=self._connect, name="renderer", daemon=True)
    self._connecting.start()

  def _connect(self) -> None:
    try:
      self._outcome = self._connector(self._recipe, directory=self._directory)
    except Exception as error:  # noqa: BLE001
      self._outcome = error
    try:
      os.write(self._wake_write, b"\0")
    except OSError:  # the window closed meanwhile
      pass

  def tell(self, *event) -> None:
    """Something that happened, for the renderer to hear before the next frame."""
    if self.connected:
      self._events.append(list(event))

  def request(self, frame: dict, screen: int) -> None:
    """Ask for a frame. *screen* comes back with it, to tell if it is still wanted."""
    if not self.ready:
      raise RuntimeError("a frame has already been asked for")
    events, self._events = self._events, []
    self._unsent += wire.encode({"t": "tick", "ev": events, **frame})
    self._asked_at = self._clock()
    self._asked_screen = screen
    self._send()

  def take_frame(self) -> Frame | None:
    frame, self._frame = self._frame, None
    return frame

  def interest(self) -> tuple[list[int], list[int]]:
    readers = [self._wake_read] if self._connecting is not None else []
    if self._socket is None:
      return readers, []
    readers.append(self._socket.fileno())
    return readers, [self._socket.fileno()] if self._unsent else []

  def deadline(self) -> float | None:
    if self._socket is None:
      return self._retry_at
    return None if self._asked_at is None else self._asked_at + _FRAME_PATIENCE

  def service(self, readable: list[int], writable: list[int]) -> None:
    now = self._clock()
    if self._connecting is not None and self._wake_read in readable:
      self._collect(now)
    elif self._socket is not None:
      if self._unsent and self._socket.fileno() in writable:
        self._send()
      if self._socket is not None and self._socket.fileno() in readable:
        self._receive()
      if self._asked_at is not None and now >= self._asked_at + _FRAME_PATIENCE:
        self.drop()
    elif self._retry_at is not None and now >= self._retry_at:
      self.start()

  def _collect(self, now: float) -> None:
    os.read(self._wake_read, 1)
    self._connecting.join()
    self._connecting = None
    outcome, self._outcome = self._outcome, None
    if self._given_up:
      if isinstance(outcome, tuple):
        outcome[0].close()
      return
    if isinstance(outcome, RendererRefused):
      # It is there and says no, which asking again will not change.
      self._report(f"flower-cursor: no flowers in this window ({outcome})")
      return
    if outcome is None or isinstance(outcome, Exception):
      if not self._complained:
        self._complained = True
        self._report(f"flower-cursor: no renderer could be started{f' ({outcome})' if outcome else ''}")
      self._retry_later(now)
      return
    self._socket, hello = outcome
    self._socket.setblocking(False)
    self._decoder = wire.Decoder()
    self.image_ids = (int(hello["first"]), int(hello["last"]))
    self.anchor_ids = (int(hello["anchors"][0]), int(hello["anchors"][1]))
    self._connected_at = now
    for message in hello.get("say", ()):
      self._report(str(message))

  def _send(self) -> None:
    try:
      while self._unsent:
        del self._unsent[: self._socket.send(self._unsent)]
    except BlockingIOError:
      pass
    except OSError:
      self.drop()

  def _receive(self) -> None:
    try:
      data = self._socket.recv(_READ)
      messages = self._decoder.feed(data) if data else None
    except BlockingIOError:
      return
    except OSError, wire.WireError:
      messages = None
    if messages is None:
      self.drop()
      return
    for header, payload in messages:
      self._asked_at = None
      self._wants = bool(header.get("wants"))
      self._frame = Frame(payload, bool(header.get("shown")), self._asked_screen)
      for message in header.get("say", ()):
        self._report(str(message))

  def drop(self, *, for_good: bool = False) -> None:
    """Give up on this renderer, and on any other if *for_good*."""
    now = self._clock()
    if self._socket is not None:
      self._socket.close()
      self._socket = None
      if now - self._connected_at >= _STEADY:
        self._retry_wait = _FIRST_RETRY
    self._unsent.clear()
    self._events.clear()
    self._frame = self._asked_at = None
    self._wants = False
    if for_good:
      self._given_up = True
      self._retry_at = None
    elif not self._closed:
      self._retry_later(now)

  def _retry_later(self, now: float) -> None:
    self._retry_at = now + self._retry_wait
    self._retry_wait = min(self._retry_wait * 2, _LONGEST_RETRY)

  def close(self) -> None:
    """Hang up without waiting; the renderer notices and tidies its own side."""
    if self._closed:
      return
    self._closed = True
    self.drop()
    if self._connecting is None:
      os.close(self._wake_read)
      os.close(self._wake_write)
