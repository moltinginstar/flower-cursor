"""Follow the cursor shape the running program asked the terminal for.

A program picks its cursor with DECSCUSR (``CSI Ps SP q``): vim shows a block in
normal mode and a beam in insert mode, and shells and other editors do the same.
A beam marks the gap before a character and a block the character itself, so the
flower stands where the cursor it replaces would have pointed.

A program that never picks one gets the left edge of the cell. Kitty's rules for
when a picked shape is dropped are from ``screen.c``: both resets drop it, and so
does entering the alternate screen, which mode 1049 undoes on the way out.
"""

from __future__ import annotations

from .vt_framer import AltScreenChange, CursorStyle, Event

# Kitty's numbers for the shapes, which its multiple-cursors protocol also uses.
UNSET = 0
BLOCK = 1
BEAM = 2
UNDERLINE = 3

# DECSCUSR's styles, blinking then steady. 0 is the terminal's own choice, and
# Kitty reads a number it does not know the same way.
_SHAPES = {1: BLOCK, 2: BLOCK, 3: UNDERLINE, 4: UNDERLINE, 5: BEAM, 6: BEAM}

# How far across its cell a flower is rooted, in cell widths.
EDGE = 0.0
MIDDLE = 0.5


def cell_anchor(shape: int) -> float:
  """Where in the cell a flower standing in for a cursor of *shape* is rooted."""
  return MIDDLE if shape in (BLOCK, UNDERLINE) else EDGE


class CursorShapeTracker:
  """The shape the program currently on screen has picked for its cursor."""

  def __init__(self) -> None:
    self.shape = UNSET
    self._saved = UNSET

  @property
  def anchor(self) -> float:
    return cell_anchor(self.shape)

  def handle(self, event: Event) -> None:
    """Consume one sequence the framer recognized in the child's output."""
    if isinstance(event, CursorStyle):
      self.shape = _SHAPES.get(event.style, UNSET)
    elif isinstance(event, AltScreenChange):
      if event.active:
        if event.saves_cursor:
          self._saved = self.shape
        self.shape = UNSET
      elif event.saves_cursor:
        self.shape = self._saved
