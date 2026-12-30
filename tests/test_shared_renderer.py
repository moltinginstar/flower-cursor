"""The shared renderer: one process drawing, and its audio, for many windows."""

import errno
import fcntl
import os
import pty
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from array import array
from pathlib import Path

import pytest

from flower_cursor import daemon, shared, wire
from flower_cursor.drawing import LocalDrawing, Recipe
from flower_cursor.lifecycle import CursorCell
from flower_cursor.mixer import Mixer
from flower_cursor.observer import DEFAULT_MANIFEST

RECIPE = Recipe(
  flowers=((str(DEFAULT_MANIFEST), None),),
  order="fixed",
  bee=None,
  unique_flowers=4,
  volume=0.0,
)
SIZE = (30, 100, 1600, 990)


def test_a_message_survives_the_wire_whole():
  left, right = socket.socketpair()
  with left, right:
    wire.send(left, {"t": "tick", "cells": [[1, 2]]}, b"\x1b_Gpixels")
    assert wire.receive(right) == ({"t": "tick", "cells": [[1, 2]]}, b"\x1b_Gpixels")
    left.close()
    with pytest.raises(wire.WireError):
      wire.receive(right)


class FakeDevice:
  def __init__(self, sample_rate):
    self.sample_rate = sample_rate
    self.events = []
    self.stream = None

  def start(self, stream):
    self.events.append("start")
    self.stream = stream

  def stop(self):
    self.events.append("stop")

  def close(self):
    self.events.append("close")


def tone(value):
  frames = yield b""
  while True:
    frames = yield array("h", [value] * frames).tobytes()


def primed(generator):
  next(generator)
  return generator


def test_one_device_plays_every_window_and_stops_when_they_all_do():
  opened = []
  mixer = Mixer(open_device=lambda rate: opened.append(FakeDevice(rate)) or opened[-1])
  first, second = mixer.channel(mixer.sample_rate), mixer.channel(mixer.sample_rate)
  assert len(opened) == 1
  device = opened[0]
  first.start(primed(tone(1000)))
  second.start(primed(tone(30000)))
  assert device.events == ["start"]
  assert list(array("h", device.stream.send(3))) == [31000] * 3
  second.stop()
  assert list(array("h", device.stream.send(2))) == [1000, 1000]
  first.stop()
  assert device.events == ["start", "stop"]
  first.start(primed(tone(5)))
  assert device.events == ["start", "stop", "start"]
  mixer.close()
  assert device.events == ["start", "stop", "start", "stop", "close"]


def test_a_mixer_that_cannot_open_says_so_to_the_voice_that_asked():
  def refuse(rate):
    raise RuntimeError("no card")

  with pytest.raises(RuntimeError, match="no card"):
    Mixer(open_device=refuse).channel(22050)


def test_two_loud_voices_clip_instead_of_wrapping():
  opened = []
  mixer = Mixer(open_device=lambda rate: opened.append(FakeDevice(rate)) or opened[-1])
  mixer.channel(mixer.sample_rate).start(primed(tone(30000)))
  mixer.channel(mixer.sample_rate).start(primed(tone(30000)))
  assert list(array("h", opened[0].stream.send(2))) == [32767, 32767]


@pytest.fixture
def renderer():
  """A renderer listening in this process, and a way to reach it."""
  directory = Path(tempfile.mkdtemp(prefix="fc-", dir="/tmp"))
  exited = []
  thread = threading.Thread(target=lambda: exited.append(daemon.serve(directory, "test", idle_exit=0.5)), daemon=True)
  thread.start()
  deadline = time.monotonic() + 5
  while not (directory / "test.sock").exists():
    assert time.monotonic() < deadline
    time.sleep(0.01)
  yield directory
  thread.join(timeout=10)
  shutil.rmtree(directory)
  assert exited == [0], "the renderer did not leave once its windows had"


class Remote:
  """A window's end of the connection, doing what `RendererLink` does but waiting."""

  def __init__(self, directory) -> None:
    accepted = shared.connect(RECIPE, directory=directory, tag="test", timeout=5)
    assert accepted is not None
    self.connection, self.hello = accepted
    self.anchor = self.hello["anchors"][0]
    self.events = []
    self.written = bytearray()
    self.state = {}

  def move_to(self, cell, cell_anchor=0.0) -> None:
    self.events.append(["move", cell.row, cell.column, cell_anchor, self.anchor, 0, 0])

  def wither(self) -> None:
    self.events.append(["wither"])

  def tick(self, cell, *, drawing=True, caret=True, cells=(), anchors=()) -> None:
    events, self.events = self.events, []
    request = {"t": "tick", "ev": events, "d": 1 / 60, "cell": [cell.row, cell.column], "vp": SIZE}
    declared = {"cells": [[each.row, each.column] for each in cells], "anchors": anchors}
    wire.send(self.connection, {**request, "drawing": drawing, "caret": caret, **declared})
    self.state, graphics = wire.receive(self.connection)
    self.written += graphics

  def close(self) -> None:
    self.connection.close()


def test_a_window_is_drawn_by_the_renderer(renderer):
  drawing = Remote(renderer)
  drawing.move_to(CursorCell(5, 10))
  for _ in range(20):
    drawing.tick(CursorCell(5, 10))
  assert b"a=T" in drawing.written
  assert drawing.state["shown"] and drawing.state["wants"]
  first, last = drawing.hello["first"], drawing.hello["last"]
  assert all(first <= int(found) <= last for found in re.findall(rb"[,;]i=(\d+)", drawing.written))
  drawing.close()


def test_the_renderer_draws_what_this_process_would_have(renderer):
  """Frame for frame the same bytes, image ids aside."""
  remote = Remote(renderer)
  here = bytearray()
  local = LocalDrawing(RECIPE, here.extend, report=print)
  anchor = local.renderer.anchor_ids[0]
  cell, others = CursorCell(5, 10), (CursorCell(7, 1), CursorCell(8, 1))
  remote.move_to(cell)
  local.move_to(cell, 0.0, anchor)
  for _ in range(10):
    remote.tick(cell)
    local.tick(1 / 60, cell, SIZE, True, (), ())
  # The program picks a block, and declares a cursor of each shape.
  remote.move_to(cell, 0.5)
  local.move_to(cell, 0.5, anchor)
  for _ in range(10):
    remote.tick(cell, cells=others, anchors=(0.5, 0.0))
    local.tick(1 / 60, cell, SIZE, True, others, (0.5, 0.0))
  # The program hides the caret and keeps its other cursors.
  remote.events += [["caret_gone"], ["anchor", 9, 3, remote.anchor + 1, 1, 0]]
  local.caret_gone()
  local.anchor_at(CursorCell(9, 3), anchor + 1, 1)
  for _ in range(10):
    remote.tick(cell, caret=False, cells=others, anchors=(0.5, 0.0))
    local.tick(1 / 60, cell, SIZE, True, others, (0.5, 0.0), caret=False)
  remote.wither()
  local.wither()
  for _ in range(10):
    remote.tick(cell, drawing=False)
    local.tick(1 / 60, cell, SIZE, False, (), ())
  remote.close()
  local.close()

  def without_ids(data):
    return re.sub(rb"([iP])=\d+", rb"\1=?", bytes(data))

  sent = without_ids(remote.written)
  assert sent and without_ids(here).startswith(sent)


def test_a_window_the_renderer_cannot_draw_is_refused_not_hung(renderer):
  broken = Recipe(
    flowers=(("/nonexistent/manifest.json", None),),
    order="fixed",
    bee=None,
    unique_flowers=1,
    volume=0.0,
  )
  with pytest.raises(shared.RendererRefused):
    shared.connect(broken, directory=renderer, tag="test", timeout=2)


@pytest.mark.parametrize("mode", [0o700, 0o710, 0o701, 0o770, 0o777], ids=oct)
def test_only_a_directory_closed_to_everyone_else_is_used(monkeypatch, tmp_path, mode):
  directory = tmp_path / "chosen"
  directory.mkdir()
  directory.chmod(mode)
  started = []
  monkeypatch.setattr(shared, "_spawn", lambda *arguments: started.append(arguments))
  # The path pytest picks can be too long for a socket, which is a refusal of its own.
  monkeypatch.setattr(shared, "_SOCKET_PATH_LIMIT", 10_000)
  assert shared._connect_shared(RECIPE, directory, "test", time.monotonic() + 0.1) is None
  assert bool(started) == (mode == 0o700)


def test_a_link_to_a_directory_is_not_used(tmp_path):
  (tmp_path / "real").mkdir(mode=0o700)
  (tmp_path / "link").symlink_to(tmp_path / "real")
  assert shared.private_directory(tmp_path / "real")
  assert not shared.private_directory(tmp_path / "link")


def test_off_means_a_renderer_per_window(monkeypatch):
  assert shared.runtime_directory({"FLOWER_CURSOR_DAEMON": "off"}) is None
  assert shared.runtime_directory({"FLOWER_CURSOR_DAEMON": "/x"}) == Path("/x")
  default = shared.runtime_directory({})
  assert default is not None and default.name == f"flower-cursor-{os.getuid()}"


def test_the_tag_changes_with_the_code(monkeypatch, tmp_path):
  package = tmp_path / "package"
  package.mkdir()
  for path in shared._PACKAGE.glob("*.py"):
    (package / path.name).write_bytes(path.read_bytes())
  monkeypatch.setattr(shared, "_PACKAGE", package)
  before = shared.build_tag()
  assert shared.build_tag() == before
  (package / "observer.py").write_text("# changed\n")
  assert shared.build_tag() != before


# Two real windows, one real renderer, and a stand-in for the sound extra.
_CHILD = """
import fcntl, os, select, struct, termios, time, tty
tty.setraw(0)
deadline = time.monotonic() + 8
while time.monotonic() < deadline:
    if select.select([0], [], [], 0.1)[0] and b'q' in os.read(0, 256):
        break
"""
_RUNNER = f"""
import sys
import tempfile
from flower_cursor.observer import main
argv = ['--buzz', '1', '--bee', '0.05', '--', sys.executable, '-c', {_CHILD!r}]
raise SystemExit(main(argv))
"""
_STUB = """
import enum, os, pathlib


class SampleFormat(enum.Enum):
    SIGNED16 = 2


class PlaybackDevice:
    def __init__(self, output_format, nchannels, sample_rate):
        self.log = pathlib.Path("device.log")
        with self.log.open("a") as handle:
            handle.write(f"opened {os.getpid()}\\n")

    def start(self, stream):
        with self.log.open("a") as handle:
            handle.write(f"frames {len(stream.send(480))}\\n")

    def stop(self):
        with self.log.open("a") as handle:
            handle.write("stopped\\n")

    def close(self):
        pass
"""


def _window(tmp_path, environment):
  master, slave = pty.openpty()
  fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", *SIZE))
  process = subprocess.Popen(
    [sys.executable, "-c", _RUNNER],
    stdin=slave,
    stdout=slave,
    stderr=subprocess.PIPE,
    cwd=tmp_path,
    env=environment,
  )
  os.close(slave)
  return process, master


def _renderer_pid(directory):
  locks = list(directory.glob("*.lock"))
  assert len(locks) == 1, locks
  # The lock is taken a moment before the process id is written into it.
  deadline = time.monotonic() + 5
  while not (written := locks[0].read_text().split()) and time.monotonic() < deadline:
    time.sleep(0.01)
  return int(written[0])


def test_a_socket_path_too_long_to_bind_is_given_up_on_at_once(tmp_path):
  directory = tmp_path / ("x" * 100)
  started = time.monotonic()
  assert shared._connect_shared(RECIPE, directory, "test", started + 5) is None
  assert time.monotonic() - started < 1


def test_a_window_that_cannot_share_gets_a_renderer_that_leaves_with_it(tmp_path):
  accepted = shared.connect(RECIPE, directory=tmp_path / ("x" * 100), tag="test", timeout=5)
  assert accepted is not None
  connection, hello = accepted
  assert hello["anchors"][0] == hello["first"]
  # Its end closes once it has read that ours did.
  connection.shutdown(socket.SHUT_WR)
  connection.settimeout(5)
  assert connection.recv(1) == b""
  connection.close()


def test_a_renderer_takes_nothing_from_the_directory_the_window_opened_in(monkeypatch, tmp_path):
  (tmp_path / "json.py").write_text("raise SystemExit(9)\n")
  monkeypatch.chdir(tmp_path)
  accepted = shared.connect(RECIPE, directory=None, timeout=5)
  assert accepted is not None
  accepted[0].close()


def test_two_real_windows_share_one_renderer_and_one_audio_device(tmp_path):
  directory = Path(tempfile.mkdtemp(prefix="fc-", dir="/tmp")) / "run"
  stub = tmp_path / "stub"
  stub.mkdir()
  (stub / "miniaudio.py").write_text(_STUB)
  environment = dict(os.environ, PYTHONPATH=str(stub), FLOWER_CURSOR_DAEMON=str(directory))
  windows = [_window(tmp_path, environment) for _ in range(2)]
  outputs = [bytearray() for _ in windows]
  tails = [b""] * len(windows)
  started = time.monotonic()
  stopped = False
  pid = None
  try:
    while time.monotonic() - started < 12:
      masters = [master for process, master in windows if process.poll() is None]
      if not masters:
        break
      readable, _, _ = select.select(masters, [], [], 0.05)
      for index, (process, master) in enumerate(windows):
        if master not in readable:
          continue
        try:
          chunk = os.read(master, 65536)
        except OSError:
          continue
        outputs[index].extend(chunk)
        queries = tails[index] + chunk
        for _ in range(queries.count(b"\x1b[?6n")):
          os.write(master, b"\x1b[?9;13R")
        tails[index] = queries[-4:]
      if pid is None and list(directory.glob("*.lock")):
        pid = _renderer_pid(directory)
      if not stopped and time.monotonic() - started >= 4:
        for _, master in windows:
          os.write(master, b"q")
        stopped = True
    for process, _ in windows:
      assert process.wait(timeout=5) == 0, process.stderr.read().decode()
      assert process.stderr.read() == b""
    for output in outputs:
      # A flower and a bee, drawn by the renderer and written by the window.
      assert b"p=1" in output and b"p=2" in output
    assert pid is not None and pid not in (p.pid for p, _ in windows)
    log = (directory / "device.log").read_text().splitlines()
    assert [line for line in log if line.startswith("opened")] == [f"opened {pid}"]
    assert "frames 960" in log
  finally:
    for process, master in windows:
      if process.poll() is None:
        process.terminate()
        process.wait(timeout=5)
      os.close(master)
    if pid is None and directory.exists() and list(directory.glob("*.lock")):
      pid = _renderer_pid(directory)
    if pid is not None:
      try:
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
          os.kill(pid, 0)
          time.sleep(0.02)
      except ProcessLookupError:
        pass
    shutil.rmtree(directory.parent, ignore_errors=True)


def test_rebuilt_artwork_gets_a_renderer_of_its_own(monkeypatch, tmp_path):
  package = tmp_path / "package"
  (package / "assets" / "rose").mkdir(parents=True)
  (package / "observer.py").write_text("# code\n")
  manifest = package / "assets" / "rose" / "manifest.json"
  manifest.write_text("{}\n")
  monkeypatch.setattr(shared, "_PACKAGE", package)
  before = shared.build_tag()
  assert shared.build_tag() == before
  # How an asset build finishes: a new file renamed over the old one.
  replacement = manifest.with_suffix(".tmp")
  replacement.write_text('{"crops": {}}\n')
  replacement.replace(manifest)
  assert shared.build_tag() != before
  own = tmp_path / "mine" / "manifest.json"
  own.parent.mkdir()
  own.write_text("{}\n")
  assert shared.build_tag(own) != shared.build_tag()


def test_a_manifest_named_from_here_is_found_from_the_renderer_too(monkeypatch, tmp_path):
  from types import SimpleNamespace

  monkeypatch.chdir(tmp_path)
  settings = SimpleNamespace(flowers=((Path("mine/manifest.json"), None),), order="fixed", bee=None, unique_flowers=4)
  recipe = Recipe.from_settings(settings, volume=0.0)
  assert recipe.manifest == str(Path.cwd() / "mine" / "manifest.json")


def test_a_renderer_that_cannot_start_is_given_up_on_at_once(monkeypatch):
  directory = Path(tempfile.mkdtemp(prefix="fc-", dir="/tmp"))
  try:
    monkeypatch.setattr(shared.sys, "executable", "/usr/bin/false")
    started = time.monotonic()
    assert shared.connect(RECIPE, directory=directory, tag="test", timeout=5) is None
    assert time.monotonic() - started < 2
  finally:
    shutil.rmtree(directory)


@pytest.fixture
def only_this_one(monkeypatch):
  """Nothing but the test's own renderer may answer, or be started."""
  monkeypatch.setattr(shared, "_spawn", lambda directory, tag: None)
  monkeypatch.setattr(shared, "_connect_private", lambda *_, **__: None)


@pytest.mark.parametrize("missing", [("sock",), ("lock",), ("sock", "lock"), None])
def test_a_renderer_whose_files_are_cleaned_away_puts_them_back(only_this_one, renderer, missing):
  staying = Remote(renderer)
  if missing is None:
    shutil.rmtree(renderer)
  else:
    for kind in missing:
      (renderer / f"test.{kind}").unlink()
  deadline = time.monotonic() + 5
  while not all((renderer / f"test.{kind}").exists() for kind in ("sock", "lock")):
    assert time.monotonic() < deadline
    time.sleep(0.02)
  assert renderer.stat().st_mode & 0o777 == 0o700
  Remote(renderer).close()
  with open(renderer / "test.lock") as lock, pytest.raises(BlockingIOError):
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
  staying.close()


def test_a_renderer_that_was_replaced_finishes_its_windows_and_leaves(only_this_one, renderer):
  staying = Remote(renderer)
  (renderer / "test.lock").unlink()
  with open(renderer / "test.lock", "a+") as other:
    fcntl.flock(other, fcntl.LOCK_EX)
    (renderer / "test.sock").unlink()
    (renderer / "test.sock").write_text("the other one's")
    time.sleep(1.5)
    staying.move_to(CursorCell(5, 10))
    staying.tick(CursorCell(5, 10))
    assert staying.state["shown"]
    staying.close()
    time.sleep(2.5)
    assert (renderer / "test.sock").read_text() == "the other one's"


def test_a_renderer_out_of_files_keeps_the_windows_it_has(only_this_one, renderer, monkeypatch):
  staying = Remote(renderer)
  accept, refusals = socket.socket.accept, []

  def refuse(server):
    if not refusals:
      refusals.append(server)
      raise OSError(errno.EMFILE, "too many open files")
    return accept(server)

  monkeypatch.setattr(socket.socket, "accept", refuse)
  Remote(renderer).close()
  assert refusals
  staying.tick(CursorCell(5, 10))
  staying.close()


def test_a_renderer_waits_for_one_that_is_leaving(only_this_one):
  directory = Path(tempfile.mkdtemp(prefix="fc-", dir="/tmp"))
  try:
    with open(directory / "test.lock", "a+") as leaving:
      fcntl.flock(leaving, fcntl.LOCK_EX)
      exited = []
      thread = threading.Thread(
        target=lambda: exited.append(daemon.serve(directory, "test", idle_exit=0.5)),
        daemon=True,
      )
      thread.start()
      time.sleep(0.5)
      assert not (directory / "test.sock").exists()
    # The old renderer's lock is gone; the new one takes over and serves.
    Remote(directory).close()
    thread.join(timeout=10)
    assert exited == [0]
  finally:
    shutil.rmtree(directory)


def test_a_renderer_leaves_a_lock_that_is_kept(monkeypatch):
  directory = Path(tempfile.mkdtemp(prefix="fc-", dir="/tmp"))
  monkeypatch.setattr(daemon, "LOCK_WAIT", 0.3)
  try:
    with open(directory / "test.lock", "a+") as staying:
      fcntl.flock(staying, fcntl.LOCK_EX)
      assert daemon.serve(directory, "test") == 0
      assert not (directory / "test.sock").exists()
  finally:
    shutil.rmtree(directory)
