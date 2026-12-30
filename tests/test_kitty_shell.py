"""The shell a Kitty `shell` line has to produce.

Kitty gives up on shell integration the moment its `shell` option names
something it does not recognize, so a wrapper installed there has to rebuild
the launch itself. These tests pin the shape of that launch.
"""

import os
from pathlib import Path

import pytest

from flower_cursor.kitty_shell import kitten_executable, shell_command, user_shell


def _program(tmp_path: Path, relative: str) -> Path:
  path = tmp_path / relative
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text("#!/bin/sh\n")
  path.chmod(0o755)
  return path


def test_the_shell_comes_from_the_environment(tmp_path: Path) -> None:
  fish = _program(tmp_path, "bin/fish")
  assert user_shell({"SHELL": str(fish)}) == str(fish)


@pytest.mark.parametrize("what", ["missing", "folder", "not executable"])
def test_a_shell_that_cannot_run_is_passed_over_for_one_that_can(tmp_path: Path, what: str) -> None:
  """The window's only program is this one, so naming a dead one would close it."""
  shell = tmp_path / "zsh"
  if what == "folder":
    shell.mkdir()
  elif what == "not executable":
    shell.write_text("#!/bin/sh\n")
  resolved = user_shell({"SHELL": str(shell)})
  assert resolved != str(shell)
  assert os.access(resolved, os.X_OK) and Path(resolved).is_file()


def test_our_own_launcher_is_never_taken_for_a_shell() -> None:
  """`SHELL` pointing at the wrapper would nest wrappers without end."""
  for name in ("flower-cursor", "flower-cursor-shell"):
    resolved = user_shell({"SHELL": f"/opt/bin/{name}"})
    assert Path(resolved).name != name


def test_a_missing_shell_variable_falls_back_to_the_password_database() -> None:
  import pwd

  expected = pwd.getpwuid(os.geteuid()).pw_shell or "/bin/sh"
  assert user_shell({}) == expected


def test_the_kitten_is_found_beside_the_kitty_that_launched_us(tmp_path: Path) -> None:
  """Kitty computes it as `dirname(kitty_exe())/kitten`; both layouts count."""
  macos = _program(tmp_path / "app", "Contents/MacOS/kitten")
  environ = {"KITTY_INSTALLATION_DIR": str(tmp_path / "app/Contents/Resources/kitty")}
  assert kitten_executable(environ) == str(macos)

  linux = _program(tmp_path / "usr", "bin/kitten")
  environ = {"KITTY_INSTALLATION_DIR": str(tmp_path / "usr/lib/kitty")}
  assert kitten_executable(environ) == str(linux)


def test_the_kitten_is_not_invented_when_kitty_is_not_around(tmp_path: Path) -> None:
  assert kitten_executable({"PATH": str(tmp_path)}) is None


def test_the_shell_is_named_outright_rather_than_guessed(tmp_path: Path) -> None:
  """`--shell .` walks up to kitty.conf's `shell` - which is this wrapper."""
  kitten = _program(tmp_path / "app", "Contents/MacOS/kitten")
  shell = _program(tmp_path, "zsh")
  command = shell_command(
    {
      "SHELL": str(shell),
      "KITTY_INSTALLATION_DIR": str(tmp_path / "app/Contents/Resources/kitty"),
    }
  )
  assert command == [str(kitten), "run-shell", "--shell", str(shell)]


def test_without_a_kitten_the_users_shell_still_starts(tmp_path: Path) -> None:
  """Integration is lost outside Kitty; the shell itself must not be."""
  shell = _program(tmp_path, "zsh")
  assert shell_command({"SHELL": str(shell), "PATH": str(tmp_path)}) == [str(shell), "-l", "-i"]
