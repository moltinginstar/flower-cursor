"""Bytes waiting for a file descriptor that may not take them yet."""

from __future__ import annotations

import os

_CHUNK = 1 << 16


class ByteQueue:
  """What has been written but not yet accepted, in order."""

  def __init__(self) -> None:
    self._data = bytearray()

  def __len__(self) -> int:
    return len(self._data)

  def append(self, data: bytes) -> None:
    self._data += data

  def clear(self) -> None:
    self._data.clear()

  def send(self, fd: int, limit: int = _CHUNK) -> bool:
    """Write what *fd* takes without waiting; False once nobody is reading it."""
    while self._data:
      with memoryview(self._data) as view:
        chunk = bytes(view[:limit])
      try:
        written = os.write(fd, chunk)
      except BlockingIOError:
        return True
      except OSError:
        self._data.clear()
        return False
      del self._data[:written]
      if written < len(chunk) or limit < _CHUNK:
        return True
    return True
