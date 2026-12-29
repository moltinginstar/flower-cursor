"""Run a terminal child behind a PTY without ever making it wait.

The loop only passes bytes. What the child writes goes to the terminal and what
the user types goes to the child, each through a queue of its own, so neither
side can stop the other: a program that is not reading its input still has its
output shown and can still be interrupted. Nothing here draws, and nothing the
callbacks do wrong ends the loop, because the user's shell is on the other side.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import pty
import select
import signal
import struct
import sys
import termios
import time
import tty
from collections import deque
from collections.abc import Callable, Sequence
from typing import NoReturn, Protocol

from .byte_queue import ByteQueue
from .cursor_report import CursorReportParser
from .focus import FOCUS_DISABLE, FOCUS_ENABLE, FocusFilter, is_typing
from .lifecycle import CursorCell
from .output_arbiter import OutputArbiter
from .vt_framer import AltScreenChange, DeviceStatusQuery, Event, FocusReporting

# DECXCPR. Kitty answers it with a `?`-marked reply, which keeps our questions
# apart from an application's own DSR conversation instead of stealing it.
_CPR_QUERY = b"\x1b[?6n"
_CPR_PARAMETER = 6
# How long a partial escape sequence is held while it could still turn out to be
# a focus report. Short enough not to be felt on a lone Escape key.
_FOCUS_HOLD = 0.02
# struct winsize: ws_row, ws_col, ws_xpixel, ws_ypixel
_WINSIZE_ZERO = struct.pack("HHHH", 0, 0, 0, 0)

_READ = 1 << 14
# How much of the child's output is taken before the other side gets a turn.
_READ_TURN = 1 << 16
# Beyond this the child is left to wait for the terminal, as it would be
# without us.
_OUTGOING_LIMIT = 1 << 18
# A paste this large into a program that is not reading is let go no further.
_INCOMING_LIMIT = 1 << 24
_QUESTION_LIMIT = 256
# The cursor is asked after whenever something could have moved it. This covers
# whatever we did not think of.
_HEARTBEAT = 0.5
# How long the terminal may take none of the last output before we leave anyway.
_FLUSH_PATIENCE = 2.0
# A gap longer than this is a pause, not a slow frame, and is not played back.
_LONGEST_STEP = 0.25


class Companion(Protocol):
  """Something with file descriptors of its own that shares the loop."""

  def start(self) -> None:
    """The child is running, so threads and processes may be started."""

  def interest(self) -> tuple[list[int], list[int]]:
    """The descriptors to wait on, for reading and for writing."""

  def deadline(self) -> float | None:
    """When it wants a turn even if nothing has happened."""

  def service(self, readable: list[int], writable: list[int]) -> None:
    """Take a turn. Must not block."""

  def settle(self) -> None:
    """The terminal is between sequences, so anything may be written to it."""


def _window_size(terminal_fd: int) -> bytes | None:
  """The window's size, pixel dimensions included.

  `termios.tcgetwinsize` reports only rows and columns. Dropping ws_xpixel
  and ws_ypixel leaves the child believing the terminal cannot report pixel
  geometry, which is how a child learns its cell size; without it `icat` and
  every other image-capable program refuses to draw.
  """
  try:
    return fcntl.ioctl(terminal_fd, termios.TIOCGWINSZ, _WINSIZE_ZERO)
  except OSError:
    return None


def _set_window_size(terminal_fd: int, size: bytes | None) -> None:
  """A size we could not read, or set, is not worth losing the window over."""
  if size is not None:
    with contextlib.suppress(OSError):
      fcntl.ioctl(terminal_fd, termios.TIOCSWINSZ, size)


def _terminate_child(child_pid: int) -> None:
  try:
    os.killpg(child_pid, signal.SIGHUP)
  except ProcessLookupError, PermissionError:
    pass


def _run_child(command: Sequence[str], window_size: bytes | None) -> NoReturn:
  """Become *command*, in a terminal that is ready for it.

  The size is set here because a quick program can ask for it before the parent
  has had a turn. Python ignores two signals, and what is ignored stays ignored
  across an exec: `yes | head` would then end in an error message.
  """
  # A failure must not fall through into the parent's loop, where a second
  # process would pass bytes for a terminal it does not own.
  try:
    _set_window_size(0, window_size)
    for number in (signal.SIGPIPE, signal.SIGXFSZ):
      signal.signal(number, signal.SIG_DFL)
    os.execvp(command[0], list(command))
  except Exception as error:  # noqa: BLE001
    print(f"flower-cursor: cannot run {command[0]}: {error}", file=sys.stderr)
  finally:
    os._exit(127)


def _exit_code(status: int) -> int:
  """The status a shell would report: 128 and the signal's number if one ended it."""
  code = os.waitstatus_to_exitcode(status)
  return code if code >= 0 else 128 - code


def _open_terminal(stdout_fd: int) -> tuple[int, int]:
  """A way to write to the terminal that never blocks, and how much at a time.

  Non-blocking belongs to an open file rather than a descriptor, and stdout's
  is shared with whoever started us, so the terminal is opened again.
  """
  try:
    return os.open(os.ttyname(stdout_fd), os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK), _READ
  except OSError:
    # Writes may then block, so each is kept to what a ready terminal takes.
    return os.dup(stdout_fd), 512


def _interrupts(master_fd: int, typed: bytes) -> int | None:
  """The signal *typed* means to the program in front, if it is just that key."""
  if len(typed) != 1:
    return None
  try:
    attributes = termios.tcgetattr(master_fd)
  except termios.error:
    return None
  if not attributes[3] & termios.ISIG:
    return None
  for index, number in (
    (termios.VINTR, signal.SIGINT),
    (termios.VQUIT, signal.SIGQUIT),
    (termios.VSUSP, signal.SIGTSTP),
  ):
    if attributes[6][index] == typed:
      return number
  return None


def _interrupt(master_fd: int, number: int) -> None:
  """Do what the terminal driver does for an interrupt key it can see.

  It cannot see one queued behind a paste that nobody is reading.
  """
  try:
    if not termios.tcgetattr(master_fd)[3] & termios.NOFLSH:
      termios.tcflush(master_fd, termios.TCIOFLUSH)
    os.killpg(os.tcgetpgrp(master_fd), number)
  except OSError, termios.error:
    pass


def _drain(queue: ByteQueue, fd: int, limit: int) -> None:
  """Give the terminal the last of the output, unless it has stopped taking it."""
  while queue:
    before = len(queue)
    _, ready, _ = select.select([], [fd], [], _FLUSH_PATIENCE)
    if not ready or not queue.send(fd, limit) or len(queue) == before:
      return


class _Signals:
  """Wakes the loop for a resize or a child's exit, whatever it is waiting on."""

  def __init__(self) -> None:
    self.resized = False
    self.fd, self._write_fd = os.pipe()
    for fd in (self.fd, self._write_fd):
      os.set_blocking(fd, False)
    self._wakeup = signal.set_wakeup_fd(self._write_fd, warn_on_full_buffer=False)
    self._handlers = {
      signal.SIGWINCH: signal.signal(signal.SIGWINCH, self._on_resize),
      signal.SIGCHLD: signal.signal(signal.SIGCHLD, lambda _signum, _frame: None),
    }

  def _on_resize(self, _signum: int, _frame: object) -> None:
    self.resized = True

  def clear(self) -> None:
    try:
      while os.read(self.fd, 512):
        pass
    except BlockingIOError:
      pass

  def close(self) -> None:
    signal.set_wakeup_fd(self._wakeup)
    for number, handler in self._handlers.items():
      signal.signal(number, handler if handler is not None else signal.SIG_DFL)
    os.close(self.fd)
    os.close(self._write_fd)


def run(
  command: Sequence[str],
  *,
  before_query: Callable[[], tuple[bytes, object]] | None = None,
  on_cursor: Callable[[CursorCell, object], None] | None = None,
  on_tick: Callable[[float], None] | None = None,
  on_close: Callable[[], None] | None = None,
  on_output: Callable[[bytes], None] | None = None,
  on_error: Callable[[Exception], None] | None = None,
  outgoing: ByteQueue | None = None,
  output_arbiter: OutputArbiter | None = None,
  stdin_filter: Callable[[bytes], bytes] | None = None,
  focus_filter: FocusFilter | None = None,
  on_focus: Callable[[bool], None] | None = None,
  wants_tick: Callable[[], bool] | None = None,
  wants_cursor: Callable[[], bool] | None = None,
  companion: Companion | None = None,
  query_interval: float = 1 / 30,
  tick_interval: float = 1 / 60,
) -> int:
  """Run *command* behind a PTY and tell the callbacks what happens to it.

  *output_arbiter* must write to *outgoing*, which the loop empties into the
  terminal; both are made here when they are not given.

  The terminal is asked where its cursor is after anything that could have
  moved it, at most every *query_interval*. *before_query* returns bytes to
  send in the same write as the question and a token that comes back with the
  answer, so the two are about the same moment. *wants_cursor* says whether
  there is anyone to tell.

  *on_tick* is called every *tick_interval* while *wants_tick* says so, or
  while the window is focused if nothing says. A tick that comes late carries
  the time that has passed, up to a limit.

  An exception from any callback goes to *on_error*, and the child carries on.
  """
  if not command:
    raise ValueError("command must not be empty")
  if query_interval <= 0:
    raise ValueError("query_interval must be positive")
  if tick_interval <= 0:
    raise ValueError("tick_interval must be positive")
  stdin_fd = sys.stdin.fileno()
  stdout_fd = sys.stdout.fileno()
  if not os.isatty(stdin_fd) or not os.isatty(stdout_fd):
    raise OSError("flower-cursor: needs a TTY on stdin and stdout")
  old_terminal = termios.tcgetattr(stdin_fd)

  # Whatever can fail comes before the fork, while there is no child to lose.
  # Read now: in the child, stdin is already the new terminal.
  window_size = _window_size(stdin_fd)
  terminal_fd, write_size = _open_terminal(stdout_fd)
  try:
    signals = _Signals()
    try:
      child_pid, master_fd = pty.fork()
    except OSError:
      signals.close()
      raise
  except OSError:
    os.close(terminal_fd)
    raise
  if child_pid == 0:
    _run_child(command, window_size)

  os.set_blocking(master_fd, False)
  outgoing = ByteQueue() if outgoing is None else outgoing
  incoming = ByteQueue()
  output_arbiter = output_arbiter or OutputArbiter(outgoing.append)
  parser = CursorReportParser()
  # A token for each question of ours, None for each of the child's.
  questions: deque[tuple[object] | None] = deque()
  pending_reassert: deque[bytes] = deque()
  now = time.monotonic()
  asking = True
  last_query = now - query_interval
  next_tick = last_tick = now
  focus_hold: float | None = None
  report_hold: float | None = None
  master_open = True
  exit_status: int | None = None

  def attempt(callback: Callable, *args, otherwise=None):
    try:
      return callback(*args)
    # The shell has to outlive any mistake made about its cursor.
    except Exception as error:  # noqa: BLE001
      if on_error is not None:
        with contextlib.suppress(Exception):
          on_error(error)
      return otherwise

  def is_focused() -> bool:
    return focus_filter is None or focus_filter.focused

  def animating() -> bool:
    if on_tick is None:
      return False
    return is_focused() if wants_tick is None else attempt(wants_tick, otherwise=False)

  def drawn() -> bool:
    return wants_cursor is None or attempt(wants_cursor, otherwise=False)

  def focus_moved(focused: bool) -> None:
    nonlocal asking, next_tick, last_tick
    if focused:
      # Time did not pass for the animation while it was not being drawn;
      # resume from now instead of replaying the gap in one step.
      last_tick = next_tick = time.monotonic()
      asking = True
    if on_focus is not None:
      attempt(on_focus, focused)

  def on_child_sequence(event: Event) -> None:
    # The child can ask for a DECXCPR report too; its reply is marked the
    # same way ours is, so claim only as many replies as we asked for.
    if isinstance(event, DeviceStatusQuery):
      if event.private and event.parameter == _CPR_PARAMETER:
        questions.append(None)
    elif focus_filter is not None:
      # The child owns the mode for itself; Kitty has to keep reporting to
      # us either way, so re-assert it. An alternate-screen switch can
      # carry a `?1004l` in the same sequence, so it re-asserts too.
      if isinstance(event, FocusReporting):
        focus_filter.child_wants_reports = event.enabled
      if isinstance(event, FocusReporting | AltScreenChange) and FOCUS_ENABLE not in pending_reassert:
        pending_reassert.append(FOCUS_ENABLE)

  def to_child(data: bytes) -> None:
    if not data:
      return
    if incoming:
      number = _interrupts(master_fd, data)
      if number is not None:
        incoming.clear()
        _interrupt(master_fd, number)
        return
    incoming.append(data)

  def from_terminal(data: bytes) -> None:
    nonlocal focus_hold, report_hold
    if focus_filter is not None:
      data, focus_changed = focus_filter.feed(data)
      if focus_changed:
        focus_moved(focus_filter.focused)
      focus_hold = time.monotonic() + _FOCUS_HOLD if focus_filter.has_pending else None
      if not data:
        return
    pieces = parser.feed(data)
    # Kitty sends keys only to the focused window, so typing
    # answers what its focus reports have not yet said.
    typed = b"".join(piece for piece in pieces if isinstance(piece, bytes))
    if focus_filter is not None and is_typing(typed) and focus_filter.typed():
      focus_moved(True)
    report_hold = time.monotonic() + _FOCUS_HOLD if parser.has_pending else None
    # The child's own reports stay where they were among the keys.
    ready = bytearray()
    for piece in pieces:
      if isinstance(piece, bytes):
        ready += piece if stdin_filter is None else attempt(stdin_filter, piece, otherwise=piece)
        continue
      question = questions.popleft() if questions else None
      if question is None:
        ready += piece.raw
      elif on_cursor is not None:
        attempt(on_cursor, piece.cell, question[0])
    to_child(bytes(ready))

  def from_child() -> None:
    """Pass on what the child has written, up to a turn's worth."""
    nonlocal master_open, asking
    taken = 0
    while taken < _READ_TURN:
      try:
        data = os.read(master_fd, _READ)
      except BlockingIOError:
        return
      except OSError:
        data = b""
      if not data:
        master_open = False
        return
      taken += len(data)
      asking = True
      output_arbiter.feed_child(data)
      if on_output is not None:
        attempt(on_output, data)

  def reap() -> bool:
    nonlocal exit_status
    if exit_status is None:
      waited_pid, status = os.waitpid(child_pid, os.WNOHANG)
      if waited_pid == child_pid:
        exit_status = status
    return exit_status is not None

  def ask(now: float) -> None:
    nonlocal asking, last_query
    prefix, token = (b"", None) if before_query is None else attempt(before_query, otherwise=(b"", None))
    output_arbiter.write(prefix + _CPR_QUERY)
    questions.append((token,))
    asking = False
    last_query = now

  if output_arbiter.on_error is None and on_error is not None:
    output_arbiter.on_error = on_error
  output_arbiter.add_listener(on_child_sequence)
  try:
    tty.setraw(stdin_fd, termios.TCSADRAIN)
    if focus_filter is not None:
      output_arbiter.write(FOCUS_ENABLE)
    _set_window_size(master_fd, _window_size(stdin_fd))
    if companion is not None:
      attempt(companion.start)
    while True:
      now = time.monotonic()
      deadlines = [report_hold, focus_hold]
      if focus_filter is not None:
        deadlines.append(focus_filter.deadline)
      if companion is not None:
        deadlines.append(attempt(companion.deadline))
      if output_arbiter.can_write:
        if is_focused() and drawn() and len(questions) < _QUESTION_LIMIT:
          deadlines.append(last_query + (query_interval if asking else max(query_interval, _HEARTBEAT)))
        # While the terminal is behind, its queue is what wakes us.
        if not outgoing and animating():
          deadlines.append(next_tick)
      else:
        deadlines.append(output_arbiter.recovery_deadline)
      due = [deadline for deadline in deadlines if deadline is not None]
      timeout = max(0.0, min(due) - now) if due else None

      readers, writers = [signals.fd], []
      if len(incoming) < _INCOMING_LIMIT:
        readers.append(stdin_fd)
      if master_open and len(outgoing) < _OUTGOING_LIMIT:
        readers.append(master_fd)
      if incoming and master_open:
        writers.append(master_fd)
      if outgoing:
        writers.append(terminal_fd)
      if companion is not None:
        extra_readers, extra_writers = attempt(companion.interest, otherwise=([], []))
        readers += extra_readers
        writers += extra_writers
      readable, writable, _ = select.select(readers, writers, [], timeout)

      if signals.fd in readable:
        signals.clear()
      if stdin_fd in readable:
        try:
          data = os.read(stdin_fd, _READ)
        except OSError:
          data = b""
        if not data:
          _terminate_child(child_pid)
          if exit_status is None:
            _, exit_status = os.waitpid(child_pid, 0)
          return _exit_code(exit_status)
        from_terminal(data)
      if master_fd in readable:
        from_child()
      if companion is not None:
        attempt(companion.service, readable, writable)
      if reap():
        # Whatever it wrote last is still in the PTY. Something it left running
        # may write there for ever, so this is not waited for to the end.
        leaving = time.monotonic() + _FLUSH_PATIENCE
        while master_open and time.monotonic() < leaving:
          ready, _, _ = select.select([master_fd], [], [], 0)
          if not ready:
            break
          from_child()
          _drain(outgoing, terminal_fd, write_size)
        return _exit_code(exit_status)

      if signals.resized:
        signals.resized = False
        _set_window_size(master_fd, _window_size(stdin_fd))
        asking = True
      now = time.monotonic()
      output_arbiter.poll(now)
      # A held partial is released once it is clear no more of it is
      # coming, so a lone Escape reaches the child a frame later
      # rather than waiting on a keystroke that may never arrive.
      if report_hold is not None and now >= report_hold:
        report_hold = None
        held = parser.flush()
        if held and stdin_filter is not None:
          held = attempt(stdin_filter, held, otherwise=held)
        to_child(held)
      if focus_filter is not None:
        if focus_hold is not None and now >= focus_hold:
          focus_hold = None
          to_child(focus_filter.flush())
        if focus_filter.expire(now):
          focus_moved(False)
      if output_arbiter.can_write:
        while pending_reassert:
          output_arbiter.write(pending_reassert.popleft())
        if companion is not None:
          attempt(companion.settle)
        if not outgoing and now >= next_tick and animating():
          attempt(on_tick, min(now - last_tick, _LONGEST_STEP))
          last_tick = now
          # Missed ticks are skipped, not made up for.
          next_tick = max(next_tick + tick_interval, now)
        wait = query_interval if asking else max(query_interval, _HEARTBEAT)
        if now >= last_query + wait and is_focused() and len(questions) < _QUESTION_LIMIT and drawn():
          ask(now)
      if incoming and master_open:
        incoming.send(master_fd)
      if outgoing:
        outgoing.send(terminal_fd, write_size)
  finally:
    # Whatever goes wrong on the way out, the terminal is given back as it was.
    try:
      attempt(output_arbiter.finish_child)
      _terminate_child(child_pid)
      if exit_status is None:
        with contextlib.suppress(ChildProcessError):
          os.waitpid(child_pid, 0)
      if on_close is not None:
        attempt(on_close)
      if focus_filter is not None:
        attempt(output_arbiter.write, FOCUS_DISABLE)
      attempt(_drain, outgoing, terminal_fd, write_size)
      signals.close()
      os.close(terminal_fd)
      os.close(master_fd)
    finally:
      # There is nothing to give back when the window itself has gone.
      with contextlib.suppress(termios.error):
        termios.tcsetattr(stdin_fd, termios.TCSAFLUSH, old_terminal)
