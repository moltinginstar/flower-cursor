import os

from flower_cursor.byte_queue import ByteQueue


def test_what_a_full_pipe_does_not_take_is_kept_in_order():
  reader, writer = os.pipe()
  os.set_blocking(writer, False)
  sent = os.urandom(1 << 20)
  queue = ByteQueue()
  queue.append(sent)
  assert queue.send(writer)
  assert 0 < len(queue) < len(sent)
  received = bytearray()
  while len(received) < len(sent):
    received += os.read(reader, 1 << 16)
    assert queue.send(writer)
  assert received == sent
  assert not len(queue)
  os.close(reader)
  os.close(writer)


def test_a_limit_sends_that_much_and_no_more():
  reader, writer = os.pipe()
  queue = ByteQueue()
  queue.append(b"abcdef")
  assert queue.send(writer, 4)
  assert os.read(reader, 100) == b"abcd"
  assert len(queue) == 2
  os.close(reader)
  os.close(writer)


def test_nobody_reading_any_more_empties_it():
  reader, writer = os.pipe()
  os.close(reader)
  queue = ByteQueue()
  queue.append(b"gone")
  assert not queue.send(writer)
  assert not len(queue)
  os.close(writer)
