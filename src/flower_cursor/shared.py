"""Find a renderer for this window, or start one.

One per-user process, `daemon`, holds Pillow, the decoded artwork and the audio
device for every wrapped window. A window that cannot share one, because the
temporary directory is unusable or it was told not to, gets one of its own over
a socket nobody else can see. Either way nothing is drawn in the wrapper.
See `docs/shared-renderer.md`.

`connect` blocks for as long as a renderer takes to start, so a window calls it
from a thread; see `renderer_link`.
"""

from __future__ import annotations

import hashlib
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import wire
from .drawing import Recipe

# Not a setting: `off` gives this window a renderer of its own and a directory
# moves the socket.
# The tests use both, and it is how to rule the renderer out when something
# looks wrong.
DAEMON_VARIABLE = "FLOWER_CURSOR_DAEMON"
OFF = "off"
# Long enough for a cold start (an interpreter, Pillow and a species) on a slow
# machine. The shell is already running; only the flowers wait for it.
STARTUP_TIMEOUT = 10.0
PROTOCOL = 2
# sun_path is 104 bytes on macOS and 108 on Linux, terminator included.
_SOCKET_PATH_LIMIT = 103

_PACKAGE = Path(__file__).resolve().parent


def build_tag(manifest: Path | None = None) -> str:
  """Name a renderer for exactly this code, interpreter and artwork.

  A window opened after an upgrade must not be drawn by the renderer the
  old code started, so the socket's name is a hash of both; the old one
  exits once the last of its own windows has closed. Artwork counts too:
  the renderer keeps what it decoded for as long as it runs, so rebuilt
  assets need a new one. Every asset build ends by replacing its
  `manifest.json`, so the manifests' identities stand for the images
  beside them without reading thousands of files at every window's open.
  """
  digest = hashlib.sha256()
  digest.update(f"{PROTOCOL}\0{sys.executable}\0{sys.version}\0".encode())
  for path in sorted(_PACKAGE.glob("*.py")):
    digest.update(path.name.encode() + b"\0" + path.read_bytes())
  manifests = set(_PACKAGE.glob("assets/*/manifest.json"))
  if manifest is not None:
    manifests.add(manifest)
  for path in sorted(manifests):
    try:
      status = path.stat()
    except OSError:
      continue
    identity = (status.st_ino, status.st_mtime_ns, status.st_size)
    digest.update(f"{path}\0{identity}\0".encode())
  return digest.hexdigest()[:16]


def runtime_directory(environ=os.environ) -> Path | None:
  """Where this user's renderers listen, or None for a renderer per window."""
  chosen = environ.get(DAEMON_VARIABLE, "").strip()
  if chosen.lower() == OFF:
    return None
  if chosen:
    return Path(chosen).absolute()
  try:
    return Path(tempfile.gettempdir()) / f"flower-cursor-{os.getuid()}"
  except OSError:
    return None


def _private_directory(directory: Path) -> bool:
  """Make the directory if needed; refuse one another user could write to."""
  try:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    status = directory.lstat()
  except OSError:
    return False
  return (
    stat.S_ISDIR(status.st_mode) and status.st_uid == os.getuid() and not status.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
  )


def _renderer_command(*arguments: str) -> list[str]:
  """How to start a renderer that imports what this process does.

  Never from the directory the window happens to be in, and not from the user's
  PYTHONPATH either if this process was kept from it.
  """
  isolation = "-I" if sys.flags.isolated else "-P"
  return [sys.executable, isolation, "-m", "flower_cursor.daemon", *arguments]


def _spawn(directory: Path, tag: str) -> None:
  """Start a renderer detached from this window: its own session, no terminal."""
  log = open(directory / f"{tag}.log", "ab")  # noqa: SIM115 - handed to the child
  try:
    launcher = subprocess.Popen(
      _renderer_command(str(directory), tag),
      stdin=subprocess.DEVNULL,
      stdout=subprocess.DEVNULL,
      stderr=log,
      cwd=directory,
      start_new_session=True,
      close_fds=True,
    )
  finally:
    log.close()
  # The launcher forks the renderer and exits at once, so the renderer is
  # nobody's child and this window cannot leave a zombie behind.
  if launcher.wait(timeout=STARTUP_TIMEOUT) != 0:
    # It failed before it could fork (an import error, most likely), and
    # waiting out the startup timeout for it would only delay the window.
    raise subprocess.SubprocessError(f"the renderer exited with {launcher.returncode}")


class RendererRefused(Exception):
  """The renderer is there and will not draw this window, and says why."""


def connect(
  recipe: Recipe,
  *,
  directory: Path | None,
  tag: str | None = None,
  timeout: float = STARTUP_TIMEOUT,
) -> tuple[socket.socket, dict] | None:
  """A connection a renderer has accepted this window on, or None."""
  deadline = time.monotonic() + timeout
  if directory is not None:
    shared = _connect_shared(recipe, directory, tag, deadline)
    if shared is not None:
      return shared
    # Whatever is wrong with sharing, a renderer of its own may still do.
    deadline = time.monotonic() + timeout
  return _connect_private(recipe, deadline)


def _greet(connection: socket.socket, recipe: Recipe, deadline: float) -> dict:
  connection.settimeout(max(0.1, deadline - time.monotonic()))
  wire.send(connection, {"t": "hello", "v": PROTOCOL, "recipe": recipe.to_json()})
  reply, _ = wire.receive(connection)
  if "error" in reply:
    raise RendererRefused(str(reply["error"]))
  return reply


def _connect_shared(
  recipe: Recipe, directory: Path, tag: str | None, deadline: float
) -> tuple[socket.socket, dict] | None:
  if not _private_directory(directory):
    return None
  tag = build_tag(Path(recipe.manifest)) if tag is None else tag
  path = str(directory / f"{tag}.sock")
  if len(os.fsencode(path)) > _SOCKET_PATH_LIMIT:
    return None
  spawned = False
  while True:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
      connection.settimeout(max(0.1, deadline - time.monotonic()))
      connection.connect(path)
      return connection, _greet(connection, recipe, deadline)
    except OSError, wire.WireError:
      connection.close()
    except BaseException:
      connection.close()
      raise
    if time.monotonic() >= deadline:
      return None
    if not spawned:
      spawned = True
      try:
        _spawn(directory, tag)
      except OSError, subprocess.SubprocessError:
        return None
    time.sleep(0.02)


def _connect_private(recipe: Recipe, deadline: float) -> tuple[socket.socket, dict] | None:
  """A renderer for this window alone, which leaves when the window does."""
  ours, theirs = socket.socketpair()
  try:
    with theirs:
      launcher = subprocess.Popen(
        _renderer_command("--fd", str(theirs.fileno())),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=(theirs.fileno(),),
        start_new_session=True,
      )
    if launcher.wait(timeout=STARTUP_TIMEOUT) != 0:
      ours.close()
      return None
    return ours, _greet(ours, recipe, deadline)
  except OSError, subprocess.SubprocessError, wire.WireError:
    ours.close()
    return None
  except BaseException:
    ours.close()
    raise
