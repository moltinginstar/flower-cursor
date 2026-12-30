"""Run a shell or editor under the cursor-observing PTY wrapper."""

from __future__ import annotations

import argparse
import fcntl
import os
import struct
import sys
import termios
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .byte_queue import ByteQueue
from .cursor_shape import CursorShapeTracker
from .cursor_visibility import CURSOR_HIDE, CURSOR_SHOW, NativeCursorPolicy
from .cwd_follower import CwdFollower
from .drawing import Recipe
from .focus import FocusFilter
from .kitty_graphics import delete_image, delete_range, plant_anchor
from .kitty_shell import shell_command, user_shell
from .lifecycle import CursorCell
from .multi_cursor import CLEAR_ALL, MultiCursorReplyFilter, MultiCursorTracker
from .output_arbiter import OutputArbiter
from .pty_runner import run
from .renderer_link import RendererLink
from .settings import (
  DEFAULT_MANIFEST,
  DEFAULT_SPECIES,
  FLOWER_CATALOG,
  FLOWER_DESCRIPTIONS,
  FLOWER_MANIFESTS,
  OFF,
  SETTINGS,
  FlowerSpec,
  Settings,
  flower_help,
  kitty_shell_requested,
  resolve,
)
from .shared import runtime_directory
from .vt_framer import AltScreenChange, CursorVisibility, Event, ScreenErased

# Everything a window is allowed to ask for lives in `settings`; these names
# are re-exported because the docs and the tests all learned them here.
__all__ = [
  "DEFAULT_MANIFEST",
  "DEFAULT_SPECIES",
  "FLOWER_CATALOG",
  "FLOWER_DESCRIPTIONS",
  "FLOWER_MANIFESTS",
  "OFF",
  "SETTINGS",
  "FlowerSpec",
  "Settings",
  "flower_help",
  "kitty_shell_requested",
  "main",
  "resolve",
  "shell_main",
]


def _version() -> str:
  """What this copy calls itself, however it was installed."""
  from importlib.metadata import PackageNotFoundError, version

  try:
    return version("flower-cursor")
  except PackageNotFoundError:
    return "unknown (running from a source tree)"


def build_parser() -> argparse.ArgumentParser:
  """The flags, every one of them generated from its `Setting`.

  Nothing here decides what a setting means or what it defaults to: a flag
  and its variable are one setting read in two places, and generating the
  flag from the same declaration the variable is read from is what keeps
  them saying the same thing.
  """
  parser = argparse.ArgumentParser(description=__doc__)
  groups = {
    False: parser,
    True: parser.add_argument_group(
      "development",
      "Knobs for working on the cursor itself, or for trading animation smoothness against the CPU it costs.",
    ),
  }
  for setting in SETTINGS:
    groups[setting.development].add_argument(
      setting.flag,
      dest=setting.attribute,
      default=None,
      metavar=setting.metavar,
      help=setting.help,
    )
  parser.add_argument(
    "--check",
    action="store_true",
    help="report whether this machine is set up to grow flowers, then exit",
  )
  parser.add_argument(
    "--version",
    action="version",
    version=f"flower-cursor {_version()}",
    help="print the version, then exit",
  )
  parser.add_argument("command", nargs=argparse.REMAINDER)
  return parser


def _given(args: argparse.Namespace) -> dict[str, str | None]:
  """The settings named on the command line, by the name they share."""
  return {setting.name: getattr(args, setting.attribute) for setting in SETTINGS}


def _resolve_command(args: argparse.Namespace) -> list[str]:
  """What to run inside the wrapper: what was asked for, or the user's shell."""
  command = args.command
  if command[:1] == ["--"]:
    command = command[1:]
  if command:
    return command
  # Started by Kitty as its `shell`, the shell we start has to be given the
  # integration Kitty would have set up itself; started by hand, it is
  # already inside an integrated shell and nesting a second one is noise.
  return shell_command() if kitty_shell_requested() else [user_shell()]


@dataclass(frozen=True, slots=True)
class _Question:
  """The moment a cursor report was asked for, to read the answer against."""

  # The image planted at the cursor in the same write, if flowers are on.
  anchor: int | None
  # Which screen, and which set of declared cursors, it was asked about.
  screen: int
  declared: int
  # What the child had written by then; see `OutputArbiter.trail`.
  printed: int
  moved: int
  after_character: bool
  feeds: int
  scrolls: int


class _Window:
  """One wrapped window: the single record of its screen, and who draws on it.

  The PTY loop calls in from several directions (a cursor report, terminal
  output, a frame timer, a focus change), and each of them reads or moves
  the same handful of things. They are attributes here rather than a set of
  closures over one long function, so what a window is made of can be read
  without reading every callback that touches it.

  Drawing is another process's work, reached through `link`. The window plants
  anchors at the cursor, says what happened, and passes finished frames on.
  Flowers are *on* from the first frame that shows one until the connection is
  lost; only then is Kitty's own cursor hidden, so a window without a renderer
  is an ordinary window.
  """

  def __init__(self, settings: Settings, *, recipe: Recipe, log_file, directory: Path | None = None) -> None:
    self.log_file = log_file
    # Set while the child owns the terminal; see `report`.
    self._session = False
    self._held: list[str] = []
    self._failed = False
    self.outgoing = ByteQueue()
    # Kitty only reports focus once it changes, and nearly every window is
    # focused when it opens, so that is where this starts; `FocusFilter`
    # gives the guess up if nothing confirms it.
    self.focused = True
    self.previous: CursorCell | None = None
    self.current_cell: CursorCell | None = None
    self._last_answer: tuple[CursorCell, _Question, int] | None = None
    # Counts the times the text is known to have scrolled between two reports.
    self._scrolled = 0
    self.output_arbiter = OutputArbiter(self.outgoing.append)
    self.output_arbiter.on_error = self.on_error
    # Kitty draws the cursors an application declares and offers no way to
    # hide them, so we track them, clear Kitty's copy as it is made, and
    # answer the state query from our own record.
    self.tracker = MultiCursorTracker()
    self.output_arbiter.add_listener(self._on_child_sequence)
    # The declared cursors as they stood at the last cursor report, which is
    # the set the caret's cell belongs with; see `on_output`.
    self.cells: tuple[CursorCell, ...] = ()
    self._declared: tuple[CursorCell, ...] = ()
    self._declaration = 0
    # Where in its cell each of them stands, taken at the cursor report too:
    # an editor leaving insert mode picks a block and steps left at once.
    self.shape = CursorShapeTracker()
    self._shape = self.shape.shape
    self.anchors: tuple[float, ...] = ()
    # An application that draws its own caret hides the terminal's first, and
    # the flower is the terminal's, so it goes. Any extra cursors keep theirs:
    # they are declared and cleared on their own, and Kitty draws them
    # whether or not the caret is showing.
    self.native_cursor = NativeCursorPolicy()
    self._child_shows_cursor = True
    self.reply_filter = MultiCursorReplyFilter(self.tracker)
    self.cwd_follower = CwdFollower()
    self.link = RendererLink(recipe, directory=directory, report=self.report)
    self.flowers_on = False
    # Counts the times the screen was wiped or switched under the flowers.
    self._screen = 0
    self._next_anchor = 0
    # Every span of image ids a renderer has drawn with here. A screen left
    # behind keeps its images until it is back, whoever drew them.
    self._spans: list[tuple[int, int]] = []
    # What could not be written at once, for the next boundary.
    self._pending: deque[bytes] = deque()
    self.focus_filter = FocusFilter()
    self._interval = settings.poll_interval
    self._tick_interval = 1 / settings.fps

  def report(self, message: str) -> None:
    """Say something is wrong without drawing it over the child's screen.

    Before the child starts, stderr is the terminal and a line there is
    read like any other startup message. Once it is running, stderr is
    still the terminal, but a line written into the middle of someone's
    prompt, editor or graphics transfer is damage rather than a message,
    so it is held until the terminal is given back.
    """
    if self._session:
      self._held.append(message)
    else:
      print(message, file=sys.stderr)

  def on_error(self, error: Exception) -> None:
    """A mistake of ours costs the flowers, never the shell."""
    if self._failed:
      return
    self._failed = True
    self.report(f"flower-cursor: no more flowers in this window ({type(error).__name__}: {error})")
    self.link.drop(for_good=True)

  def _follow(self, data: bytes) -> None:
    """Write *data* right behind the sequence being handled, or soon after."""
    if not self.output_arbiter.follow(data):
      self._pending.append(data)

  def _on_child_sequence(self, event: Event) -> None:
    self.tracker.handle(event)
    self.shape.handle(event)
    if isinstance(event, CursorVisibility):
      self._child_shows_cursor = event.visible
      # The answer rides in the same write as the request: written after it,
      # Kitty can draw a frame between the two, and the native block caret
      # flashes under the flower.
      if event.visible and self.flowers_on:
        self._follow(CURSOR_HIDE)
      if self.native_cursor.child_set(event.visible, time.monotonic()):
        self._caret_ownership_changed()
    elif isinstance(event, AltScreenChange) or (isinstance(event, ScreenErased) and not event.soft):
      self._screen_changed()
    # Behind the very sequence that placed them, so Kitty has no frame to
    # draw its own cursors in. Where nothing can follow, the tick does it.
    if self.flowers_on and self.tracker.suppression_due and self.output_arbiter.follow(CLEAR_ALL):
      self.tracker.take_suppression()

  def _screen_changed(self) -> None:
    """The flowers went with the screen they were on."""
    self._screen += 1
    # Leftovers on the screen that is showing now, from the last time it was.
    for span in self._spans:
      self._follow(delete_range(*span))
    self.link.tell("screen")
    self.current_cell = self.previous = self._last_answer = None
    self.cells = self.anchors = ()

  def before_query(self) -> tuple[bytes, _Question]:
    """Plant an anchor in the same write as the question it goes with."""
    anchor = None
    if self.link.connected and self.focused:
      first, last = self.link.anchor_ids
      anchor = first + self._next_anchor % (last - first + 1)
      self._next_anchor += 1
    question = _Question(anchor, self._screen, self._declaration, *self.output_arbiter.trail)
    return b"" if anchor is None else plant_anchor(anchor), question

  def _note_scrolling(self, question: _Question) -> None:
    """Count a scroll if the child has made one since the last report.

    A line feed scrolls only at the bottom of the screen, and programs also
    use it just to go down a line, so it counts once there have been more of
    them than there were lines left below the cursor.
    """
    if self._last_answer is None:
      return
    cell, asked, _ = self._last_answer
    row = cell.row + question.feeds - asked.feeds
    if question.scrolls != asked.scrolls or not 0 <= row < self.tracker.screen_size[0]:
      self._scrolled += 1

  def _standing(self, cell: CursorCell, question: _Question) -> tuple[CursorCell, int]:
    """Where the cursor is drawn, and how far to its right the anchor went.

    A cursor that has filled the last column waits there, one past the end,
    until the next character wraps it. That is where an anchor is planted, but
    the report names the start of the next line, or the last column if the
    cursor is on the bottom row.
    """
    offset = 0
    last_column = self.tracker.screen_size[1] - 1
    if question.after_character:
      if cell.column == 0 and cell.row > 0:
        cell, offset = CursorCell(cell.row - 1, last_column), 1
      elif cell.column == last_column and self._last_answer is not None:
        # Reported there twice with nothing but characters printed in
        # between: the first of them filled the column.
        before, asked, waiting = self._last_answer
        if before == cell and question.moved == asked.moved and (waiting or question.printed > asked.printed):
          offset = 1
    self._last_answer = cell, question, offset
    return cell, offset

  def on_cursor(self, reported: CursorCell, question: _Question) -> None:
    if question.screen != self._screen:
      return
    if question.declared != self._declaration:
      self._discard(question.anchor)
      return
    self._note_scrolling(question)
    cell, offset = self._standing(reported, question)
    self.current_cell = cell
    self.tracker.main_cursor = cell
    self.cells = self.tracker.cells
    self.anchors = self.tracker.anchors(self.shape.anchor)
    # A reply still in flight when focus was lost, or when the caret was
    # handed to the child, must not call the withering flower back.
    if question.anchor is not None:
      where = cell.row, cell.column
      if not self.focused or not self.link.connected:
        self._discard(question.anchor)
      elif self.caret_is_ours():
        self.link.tell("move", *where, self.shape.anchor, question.anchor, offset, self._scrolled)
      else:
        self.link.tell("anchor", *where, question.anchor, offset, self._scrolled)
    if cell == self.previous:
      return
    self.previous = cell
    if self.log_file is not None:
      self.log_file.write(f"{time.time():.6f} {cell.row} {cell.column}\n")
      self.log_file.flush()

  def _discard(self, anchor: int | None) -> None:
    if anchor is not None:
      self._pending.append(delete_image(image_id=anchor))

  def on_output(self, data: bytes) -> None:
    """Read a chunk of the child's output, which may make answers in flight stale.

    An editor counts the caret among the cursors it declares, and the caret's
    flower is already drawn, so the drawing has to know which one that is.
    The caret is asked after and the declaration is not: between a new set and
    the next report, the last known caret can sit on a different cursor's cell.
    So a new set waits for a report that was asked for after it, and until
    then the flowers stay where the last matching pair put them. A new shape
    waits the same way, for the cell it was picked for.
    """
    reported = self.cwd_follower.feed(data)
    if reported is not None:
      # Kitty reads the foreground process's directory when it cannot
      # trust the cursor position, and that process is us.
      try:
        os.chdir(reported)
      except OSError, ValueError:
        pass
    declared, self._declared = self._declared, self.tracker.cells
    shape, self._shape = self._shape, self.shape.shape
    if self._declared != declared or self._shape != shape:
      self._declaration += 1

  def _caret_ownership_changed(self) -> None:
    """Leave, or come back, now that the child has taken or dropped the caret.

    Handing the caret over is the same departure as losing focus: the
    flower withers rather than blinks out, the bee goes quiet, and the next
    cursor report after the caret comes back buds a new flower.
    """
    if not self.caret_is_ours():
      self.link.tell("caret_gone")

  def caret_is_ours(self) -> bool:
    """Whether the caret is still the flower's to draw, or the child's now."""
    return not self.native_cursor.child_draws_caret

  def wants_cursor(self) -> bool:
    """Whether anyone here would use the answer to a cursor report.

    The extra cursors' flowers hang on what is planted at the caret, hidden or
    not, and a new set of them, or the end of the last one, is taken in then.
    """
    needed = self.caret_is_ours() or self.tracker.cells or self.cells
    return bool(needed) and (self.link.connected or self.log_file is not None)

  def _window_size(self) -> tuple[int, int, int, int]:
    rows, columns, width, height = struct.unpack(
      "HHHH", fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, b"\0" * 8)
    )
    if rows and columns:
      self.tracker.screen_size = (rows, columns)
    return rows, columns, width, height

  def on_tick(self, duration: float) -> None:
    """Ask for the next frame."""
    cell = self.current_cell
    drawing = self.focused
    self.link.request(
      {
        "d": duration,
        "cell": None if cell is None else [cell.row, cell.column],
        "vp": self._window_size(),
        "drawing": drawing,
        "caret": self.caret_is_ours(),
        "cells": [[each.row, each.column] for each in self.cells] if drawing else [],
        "anchors": self.anchors if drawing else (),
      },
      self._screen,
    )

  def on_focus(self, is_focused: bool) -> None:
    self.focused = is_focused
    # Kitty draws no caret in an inactive split, so neither do we. The
    # flowers leave the only way flowers ever leave (they wither), and the
    # pane keeps drawing until they have, then goes idle. Coming back needs
    # nothing: with the old flowers gone, the next cursor report buds a new
    # one and it grows in. The bee is still on its way out, but it is on
    # its way out of a pane nobody is looking at.
    if not is_focused:
      self.link.tell("wither")

  def wants_tick(self) -> bool:
    """Whether to ask for a frame: one is not on its way, and something may move."""
    return self.link.ready and (self.focused or self.link.unfinished)

  # What the PTY loop asks of a companion; see `pty_runner.Companion`.

  def start(self) -> None:
    self._window_size()
    self.link.start()

  def interest(self) -> tuple[list[int], list[int]]:
    return self.link.interest()

  def deadline(self) -> float | None:
    return self.link.deadline()

  def service(self, readable: list[int], writable: list[int]) -> None:
    self.link.service(readable, writable)
    # A caret that has been gone longer than a redraw belongs to the child.
    if self.native_cursor.poll(time.monotonic()):
      self._caret_ownership_changed()

  def settle(self) -> None:
    """Write what was waiting for the child to be between sequences."""
    write = self.output_arbiter.write
    if self._pending:
      write(b"".join(self._pending))
      self._pending.clear()
    if self.link.connected:
      if self.link.image_ids not in self._spans:
        self._spans.append(self.link.image_ids)
    elif self.flowers_on:
      write(self._take_down())
    frame = self.link.take_frame()
    if frame is not None and frame.screen == self._screen:
      # One write, so there is no moment with two cursors, or with none.
      write(frame.data + self._turn_on() if frame.shown else frame.data)
    if self.flowers_on:
      suppression = self.tracker.take_suppression()
      if suppression:
        write(suppression)

  def _turn_on(self) -> bytes:
    """Have Kitty stop drawing the cursor that is a flower now."""
    if self.flowers_on:
      return b""
    self.flowers_on = True
    return CURSOR_HIDE

  def _take_down(self) -> bytes:
    """Give the cursors back to Kitty, with nothing of ours left behind."""
    self.flowers_on = False
    return b"".join(
      (
        *(delete_range(*span) for span in self._spans),
        CURSOR_SHOW if self._child_shows_cursor else b"",
        self.tracker.redeclaration(),
      )
    )

  def close_graphics(self) -> None:
    self.output_arbiter.write(b"".join(delete_range(*span) for span in self._spans) + CURSOR_SHOW)
    self.link.close()

  def run(self, command: list[str]) -> int:
    self._session = True
    try:
      return run(
        command,
        before_query=self.before_query,
        on_cursor=self.on_cursor,
        on_tick=self.on_tick,
        on_close=self.close_graphics,
        on_output=self.on_output,
        on_error=self.on_error,
        outgoing=self.outgoing,
        output_arbiter=self.output_arbiter,
        stdin_filter=self.reply_filter.feed,
        focus_filter=self.focus_filter,
        on_focus=self.on_focus,
        wants_tick=self.wants_tick,
        wants_cursor=self.wants_cursor,
        companion=self,
        query_interval=self._interval,
        tick_interval=self._tick_interval,
      )
    finally:
      self._session = False
      for message in self._held:
        print(message, file=sys.stderr)
      self._held.clear()
      if self.log_file is not None:
        self.log_file.close()


def _open_log(path: Path | None):
  """The cursor log, which is not worth a window if it cannot be written."""
  if path is None:
    return None
  try:
    return path.open("w")
  except OSError as error:
    print(f"flower-cursor: not logging ({error})", file=sys.stderr)
    return None


def main(argv: list[str] | None = None) -> int:
  args = build_parser().parse_args(argv)
  given = _given(args)
  if args.check:
    # Answered before anything opens a PTY or draws: the point of asking is
    # that something is wrong, and a report that needs a working install to
    # print is no use to the person whose install is broken. It is given
    # the same settings a window would run with, so what it describes is
    # this invocation rather than an idealized one.
    from .check import run_check

    return run_check(resolve(given))
  settings = resolve(given)
  command = _resolve_command(args)
  volume = settings.buzz
  if volume > 0 and settings.bee is None:
    # The buzz is the bee's; there is nothing here to make the sound.
    print("flower-cursor: no bee to buzz, staying silent", file=sys.stderr)
    volume = 0.0
  window = _Window(
    settings,
    recipe=Recipe.from_settings(settings, volume),
    log_file=_open_log(settings.log),
    directory=runtime_directory(),
  )
  return window.run(command)


def shell_main() -> int:
  return main(sys.argv[1:])


if __name__ == "__main__":
  raise SystemExit(main())
