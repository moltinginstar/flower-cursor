"""How a wrapper and the shared renderer talk: one framed message at a time.

Each message is two big-endian 32-bit lengths, a JSON header of that first
length, and an opaque payload of the second: graphics bytes on the way back,
nothing on the way there. JSON rather than pickle because the renderer
decodes whatever arrives on its socket; the socket is the user's own, but a
format that cannot run code is still the one to read it with.
"""

from __future__ import annotations

import json
import socket
import struct

_LENGTHS = struct.Struct("!II")
# Far above any real header; a larger one means the stream is not ours.
_MAX_HEADER = 1 << 20
_MAX_PAYLOAD = 1 << 28


class WireError(ConnectionError):
  """The other end went away, or sent something that is not a message."""


def encode(header: dict, payload: bytes = b"") -> bytes:
  encoded = json.dumps(header, separators=(",", ":")).encode()
  return _LENGTHS.pack(len(encoded), len(payload)) + encoded + payload


def send(connection: socket.socket, header: dict, payload: bytes = b"") -> None:
  connection.sendall(encode(header, payload))


def receive(connection: socket.socket) -> tuple[dict, bytes]:
  header_length, payload_length = _lengths(_exactly(connection, _LENGTHS.size))
  return _header(_exactly(connection, header_length)), _exactly(connection, payload_length)


class Decoder:
  """The same messages, out of whatever pieces they arrive in."""

  def __init__(self) -> None:
    self._buffer = bytearray()

  def feed(self, data: bytes) -> list[tuple[dict, bytes]]:
    self._buffer += data
    messages = []
    while len(self._buffer) >= _LENGTHS.size:
      header_length, payload_length = _lengths(self._buffer[: _LENGTHS.size])
      payload_at = _LENGTHS.size + header_length
      end = payload_at + payload_length
      if len(self._buffer) < end:
        break
      header = _header(self._buffer[_LENGTHS.size : payload_at])
      messages.append((header, bytes(self._buffer[payload_at:end])))
      del self._buffer[:end]
    return messages


def _lengths(encoded: bytes | bytearray) -> tuple[int, int]:
  header_length, payload_length = _LENGTHS.unpack(encoded)
  if header_length > _MAX_HEADER or payload_length > _MAX_PAYLOAD:
    raise WireError("message too large")
  return header_length, payload_length


def _header(encoded: bytes | bytearray) -> dict:
  try:
    header = json.loads(encoded)
  except ValueError as error:
    raise WireError(f"unreadable header ({error})") from None
  if not isinstance(header, dict):
    raise WireError("header is not an object")
  return header


def _exactly(connection: socket.socket, length: int) -> bytes:
  buffer = bytearray()
  while len(buffer) < length:
    chunk = connection.recv(min(length - len(buffer), 1 << 20))
    if not chunk:
      raise WireError("connection closed")
    buffer.extend(chunk)
  return bytes(buffer)
