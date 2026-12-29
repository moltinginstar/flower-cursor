"""The wrapper's end of the connection to whoever draws, which must never hold it up."""

import select
import socket

import pytest

from flower_cursor import renderer_link, wire
from flower_cursor.renderer_link import RendererLink
from flower_cursor.shared import RendererRefused

HELLO = {"first": 1000, "last": 9000, "anchors": [1000, 1999]}


class Renderers:
  """Hands out connections, or whatever else it was told to answer with."""

  def __init__(self) -> None:
    self.answers = []
    self.ends = []
    self.asked = 0
    self.now = 100.0
    self.said = []

  def connect(self, _recipe, *, directory):
    self.asked += 1
    answer = self.answers.pop(0) if self.answers else "yes"
    if isinstance(answer, Exception):
      raise answer
    if answer is None:
      return None
    ours, theirs = socket.socketpair()
    self.ends.append(theirs)
    return ours, HELLO

  def link(self) -> RendererLink:
    return RendererLink(None, directory=None, report=self.said.append, connector=self.connect, clock=lambda: self.now)


@pytest.fixture
def renderers():
  made = Renderers()
  yield made
  for end in made.ends:
    end.close()


def serve(link) -> None:
  readers, writers = link.interest()
  readable, writable, _ = select.select(readers, writers, [], 5)
  assert readable or writable
  link.service(readable, writable)


def test_a_frame_comes_back_with_the_screen_it_was_asked_for(renderers):
  link = renderers.link()
  link.start()
  assert not link.ready
  serve(link)
  assert link.ready and link.anchor_ids == (1000, 1999)
  link.tell("move", 1, 2, 0.0, 1000, 0)
  link.request({"d": 0.1}, 7)
  assert not link.ready
  header, _ = wire.receive(renderers.ends[0])
  assert header == {"t": "tick", "ev": [["move", 1, 2, 0.0, 1000, 0]], "d": 0.1}
  wire.send(renderers.ends[0], {"wants": True, "shown": True}, b"picture")
  serve(link)
  frame = link.take_frame()
  assert (frame.data, frame.shown, frame.screen) == (b"picture", True, 7)
  assert link.ready and link.unfinished


def test_a_renderer_that_does_not_answer_is_given_up_and_another_is_asked(renderers):
  link = renderers.link()
  link.start()
  serve(link)
  link.request({}, 0)
  renderers.now += renderer_link._FRAME_PATIENCE - 0.01
  link.service([], [])
  assert link.connected
  renderers.now += 0.02
  link.service([], [])
  assert not link.connected
  renderers.now = link.deadline()
  link.service([], [])
  serve(link)
  assert link.connected and renderers.asked == 2


def test_a_renderer_that_dies_is_replaced(renderers):
  link = renderers.link()
  link.start()
  serve(link)
  link.request({}, 0)
  renderers.ends[0].close()
  serve(link)
  assert not link.connected and link.take_frame() is None
  renderers.now = link.deadline()
  link.service([], [])
  serve(link)
  assert link.ready


def test_nonsense_from_the_renderer_is_a_lost_renderer(renderers):
  link = renderers.link()
  link.start()
  serve(link)
  renderers.ends[0].sendall(b"\xff" * 64)
  serve(link)
  assert not link.connected


def test_failing_to_start_one_is_said_once_and_tried_ever_less_often(renderers):
  renderers.answers = [None, OSError("no room"), None]
  link = renderers.link()
  link.start()
  waits = []
  for _ in range(3):
    serve(link)
    assert not link.connected
    waits.append(link.deadline() - renderers.now)
    renderers.now = link.deadline()
    link.service([], [])
  assert waits[0] < waits[1] < waits[2]
  assert len(renderers.said) == 1
  serve(link)
  assert link.connected


def test_a_refusal_is_final(renderers):
  renderers.answers = [RendererRefused("another version")]
  link = renderers.link()
  link.start()
  serve(link)
  assert link.deadline() is None and link.interest() == ([], [])
  assert "another version" in renderers.said[0]


def test_a_connection_that_arrives_after_giving_up_is_not_used(renderers):
  link = renderers.link()
  link.start()
  link.drop(for_good=True)
  serve(link)
  assert not link.connected and link.deadline() is None
  assert renderers.ends[0].recv(1) == b""
