from flower_cursor.cursor_report import CursorReport, CursorReportParser
from flower_cursor.lifecycle import CursorCell


def test_parser_extracts_reports_and_preserves_normal_input() -> None:
  assert CursorReportParser().feed(b"hello\x1b[?3;9Rworld") == (
    b"hello",
    CursorReport(CursorCell(2, 8), b"\x1b[?3;9R"),
    b"world",
  )


def test_parser_handles_a_report_split_across_reads() -> None:
  parser = CursorReportParser()

  assert parser.feed(b"before\x1b[?12;") == (b"before",)
  assert parser.feed(b"4Rafter") == (CursorReport(CursorCell(11, 3), b"\x1b[?12;4R"), b"after")


def test_parser_does_not_consume_other_csi_sequences() -> None:
  assert CursorReportParser().feed(b"\x1b[2J\x1b[H") == (b"\x1b[2J\x1b[H",)


def test_an_applications_own_cpr_reply_is_left_alone() -> None:
  """A plain DSR reply belongs to whoever asked for it, not to us."""
  assert CursorReportParser().feed(b"\x1b[3;9R") == (b"\x1b[3;9R",)


def test_an_application_reply_split_across_reads_is_still_forwarded_whole() -> None:
  parser = CursorReportParser()

  assert parser.feed(b"\x1b[") == ()
  assert parser.feed(b"3;9Rtyping") == (b"\x1b[3;9Rtyping",)
