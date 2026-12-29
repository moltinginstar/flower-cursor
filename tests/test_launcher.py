"""The Kitty launcher starts the installed runtime and otherwise still leaves a usable terminal."""

import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[1]


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
  """A copy of the launcher and installer in a checkout of their own, with no runtime yet."""
  root = tmp_path / "checkout"
  (root / "kitty").mkdir(parents=True)
  shutil.copy2(REPOSITORY / "kitty" / "flower-cursor-shell", root / "kitty" / "flower-cursor-shell")
  shutil.copy2(REPOSITORY / "install.sh", root / "install.sh")
  (root / "pyproject.toml").write_text("")
  return root


def _script(path: Path, body: str) -> Path:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(f"#!/bin/sh\n{body}")
  path.chmod(0o755)
  return path


def _environment(tmp_path: Path) -> dict[str, str]:
  bin_directory = tmp_path / "bin"
  shell = _script(bin_directory / "user-shell", 'printf "shell:%s:%s\\n" "$PWD" "$*"\n')
  # A uv that fails loudly: opening a window must not need uv at all.
  _script(bin_directory / "uv", "echo uv-was-called >&2\nexit 97\n")
  # Exclude Kitty's kitten so the plain shell is observed directly.
  return {"PATH": f"{bin_directory}:/usr/bin:/bin", "SHELL": str(shell), "HOME": str(tmp_path)}


def _launch(checkout: Path, env: dict[str, str], cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
  return subprocess.run(
    [str(checkout / "kitty" / "flower-cursor-shell"), *args],
    cwd=cwd,
    env=env,
    capture_output=True,
    text=True,
    timeout=20,
    check=False,
  )


def _fake_runtime(checkout: Path, body: str) -> None:
  _script(checkout / ".runtime" / "bin" / "python", body)


@pytest.mark.parametrize("virtual_env", [None, "/somewhere/else/.venv"])
def test_the_runtime_starts_with_the_windows_environment_untouched(
  checkout: Path, tmp_path: Path, virtual_env: str | None
) -> None:
  _fake_runtime(
    checkout,
    'printf "runtime:%s\\n" "$PWD" "$PATH" "${VIRTUAL_ENV-unset}" "$FLOWER_CURSOR_KITTY_SHELL" "$1"\n',
  )
  env = _environment(tmp_path)
  if virtual_env is not None:
    env["VIRTUAL_ENV"] = virtual_env
  result = _launch(checkout, env, tmp_path)
  assert result.returncode == 0
  assert "uv-was-called" not in result.stderr
  assert result.stdout.splitlines() == [
    f"runtime:{tmp_path}",
    f"runtime:{env['PATH']}",
    f"runtime:{virtual_env or 'unset'}",
    "runtime:on",
    "runtime:-I",
  ]


def test_the_shells_exit_status_is_the_windows(checkout: Path, tmp_path: Path) -> None:
  _fake_runtime(checkout, "exit 3\n")
  result = _launch(checkout, _environment(tmp_path), tmp_path)
  assert result.returncode == 3
  # No second shell after the first one exits: the window closes.
  assert "shell:" not in result.stdout


def test_a_missing_runtime_opens_the_users_shell(checkout: Path, tmp_path: Path) -> None:
  result = _launch(checkout, _environment(tmp_path), tmp_path)
  assert result.returncode == 0
  assert result.stdout == f"shell:{tmp_path}:-l -i\n"
  assert f"sh '{checkout}/install.sh'" in result.stderr


def test_a_runtime_whose_python_is_gone_opens_the_users_shell(checkout: Path, tmp_path: Path) -> None:
  # What a removed system Python leaves behind: the environment's interpreter
  # is a symlink to nothing.
  (checkout / ".runtime" / "bin").mkdir(parents=True)
  (checkout / ".runtime" / "bin" / "python").symlink_to(tmp_path / "removed" / "python3.14")
  result = _launch(checkout, _environment(tmp_path), tmp_path)
  assert result.returncode == 0
  assert result.stdout == f"shell:{tmp_path}:-l -i\n"
  assert "no working runtime" in result.stderr


def test_a_runtime_that_cannot_import_the_package_opens_the_users_shell(checkout: Path, tmp_path: Path) -> None:
  # A real interpreter with no flower_cursor installed in it.
  base = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
  (checkout / ".runtime" / "bin").mkdir(parents=True)
  (checkout / ".runtime" / "bin" / "python").symlink_to(base)
  # Neither the user's PYTHONPATH nor the window's directory may supply it.
  env = _environment(tmp_path) | {"PYTHONPATH": str(REPOSITORY / "src")}
  result = _launch(checkout, env, REPOSITORY / "src")
  assert result.returncode == 0
  assert result.stdout == f"shell:{REPOSITORY / 'src'}:-l -i\n"
  assert "the wrapper failed (No module named 'flower_cursor')" in result.stderr
  assert f"sh '{checkout}/install.sh'" in result.stderr


@pytest.mark.parametrize(
  ("body", "status", "output"),
  [("raise OSError('out of ptys')", 0, "shell:{}:-l -i\n"), ("return 3", 3, ""), ("raise SystemExit(4)", 4, "")],
)
def test_a_wrapper_that_breaks_leaves_a_shell(
  checkout: Path, tmp_path: Path, body: str, status: int, output: str
) -> None:
  package = tmp_path / "library" / "flower_cursor"
  package.mkdir(parents=True)
  (package / "__init__.py").touch()
  (package / "observer.py").write_text(f"def main(arguments):\n  {body}\n")
  # Everything but the isolation, which would keep the stand-in out.
  _fake_runtime(checkout, f"shift\nPYTHONPATH='{package.parent}' exec '{sys.executable}' \"$@\"\n")
  result = _launch(checkout, _environment(tmp_path), tmp_path)
  assert result.returncode == status
  assert result.stdout == output.format(tmp_path)
  assert ("out of ptys" in result.stderr) == (status == 0)


def test_the_fallback_marker_does_not_reach_the_shell(checkout: Path, tmp_path: Path) -> None:
  bin_directory = tmp_path / "bin"
  env = _environment(tmp_path)
  _script(bin_directory / "user-shell", 'printf "marker:%s\\n" "${FLOWER_CURSOR_LAUNCH_FAILED-unset}"\n')
  env["FLOWER_CURSOR_LAUNCH_FAILED"] = "1"
  result = _launch(checkout, env, tmp_path)
  assert result.stdout == "marker:unset\n"


def test_environment_lookup_goes_straight_to_the_shell(checkout: Path, tmp_path: Path) -> None:
  _fake_runtime(checkout, "echo runtime-was-started\nexit 99\n")
  result = _launch(checkout, _environment(tmp_path), tmp_path, "-l", "-i", "-c", "command env -0")
  assert result.returncode == 0
  assert result.stdout == f"shell:{tmp_path}:-l -i -c command env -0\n"


@pytest.mark.parametrize("missing", ["/nowhere/fish", "/usr", "no-such-shell-anywhere"])
def test_a_shell_that_cannot_run_is_not_the_one_opened(checkout: Path, tmp_path: Path, missing: str) -> None:
  # The account's own shell is the next choice, and here that one is gone too.
  env = _environment(tmp_path) | {"SHELL": missing}
  for lookup in ("getent", "dscl"):
    _script(tmp_path / "bin" / lookup, "echo UserShell: /nowhere/zsh\n")
  _script(tmp_path / "bin" / "kitten", 'printf "kitten:%s\\n" "$@"\n')
  assert _launch(checkout, env, tmp_path).stdout.splitlines()[-1] == "kitten:/bin/sh"
  assert _launch(checkout, env, tmp_path, "-c", "echo answered").stdout == "answered\n"


def _install(checkout: Path, tmp_path: Path, *args: str) -> list[str]:
  """Run the installer against a recording uv and return the sync it asked for."""
  env = _environment(tmp_path)
  _script(
    tmp_path / "bin" / "uv",
    f'printf "%s\\n" "UV_PROJECT_ENVIRONMENT=$UV_PROJECT_ENVIRONMENT" "$@" > {tmp_path / "uv-call"}\n',
  )
  env["KITTY_CONFIG_DIRECTORY"] = str(tmp_path / "kitty-config")
  result = subprocess.run(
    ["sh", str(checkout / "install.sh"), *args], env=env, capture_output=True, text=True, timeout=20, check=False
  )
  assert result.returncode == 0, result.stderr
  return (tmp_path / "uv-call").read_text().splitlines()


def test_the_installer_provisions_a_private_managed_runtime(checkout: Path, tmp_path: Path) -> None:
  call = _install(checkout, tmp_path)
  assert call[0] == f"UV_PROJECT_ENVIRONMENT={checkout}/.runtime"
  assert call[1:3] == ["sync", "--directory"]
  assert {"--locked", "--no-dev", "--inexact", "--managed-python"} <= set(call)
  assert "--extra" not in call


def test_the_installer_adds_sound_when_asked(checkout: Path, tmp_path: Path) -> None:
  call = _install(checkout, tmp_path, "--sound")
  assert call[call.index("--extra") + 1] == "sound"


def test_an_update_keeps_sound_the_runtime_already_has(checkout: Path, tmp_path: Path) -> None:
  (checkout / ".runtime" / "lib" / "python3.14" / "site-packages" / "miniaudio-1.71.dist-info").mkdir(parents=True)
  call = _install(checkout, tmp_path)
  assert call[call.index("--extra") + 1] == "sound"


def test_the_installer_leaves_kitty_alone_when_the_runtime_fails(checkout: Path, tmp_path: Path) -> None:
  env = _environment(tmp_path) | {"KITTY_CONFIG_DIRECTORY": str(tmp_path / "kitty-config")}
  result = subprocess.run(
    ["sh", str(checkout / "install.sh"), "--configure"],
    env=env,
    capture_output=True,
    text=True,
    timeout=20,
    check=False,
  )
  assert result.returncode != 0
  assert not (tmp_path / "kitty-config" / "kitty.conf").exists()


def _configure(checkout: Path, tmp_path: Path, *args: str, **variables: str) -> subprocess.CompletedProcess[str]:
  """Run the installer's config step in a home of its own."""
  env = _environment(tmp_path) | variables
  _script(tmp_path / "bin" / "uv", "exit 0\n")
  return subprocess.run(
    ["sh", str(checkout / "install.sh"), *args], env=env, capture_output=True, text=True, timeout=20, check=False
  )


def _config(path: Path, text: str = "font_size 13\n") -> Path:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(text)
  return path


def test_a_linked_config_is_changed_where_it_really_is(checkout: Path, tmp_path: Path) -> None:
  real = _config(tmp_path / "dotfiles" / "kitty.conf")
  real.chmod(0o600)
  link = tmp_path / ".config" / "kitty" / "kitty.conf"
  link.parent.mkdir(parents=True)
  link.symlink_to("../../dotfiles/kitty.conf")

  assert _configure(checkout, tmp_path, "--configure").returncode == 0
  assert link.is_symlink()
  assert "flower-cursor-shell" in real.read_text()
  assert real.stat().st_mode & 0o777 == 0o600
  assert _configure(checkout, tmp_path, "--uninstall").returncode == 0
  assert link.is_symlink()
  assert real.read_text() == "font_size 13\n"


def test_a_config_that_cannot_be_written_is_left_alone(checkout: Path, tmp_path: Path) -> None:
  real = _config(tmp_path / "store" / "kitty.conf")
  link = tmp_path / ".config" / "kitty" / "kitty.conf"
  link.parent.mkdir(parents=True)
  link.symlink_to(real)
  real.chmod(0o444)
  real.parent.chmod(0o555)
  try:
    result = _configure(checkout, tmp_path, "--configure")
  finally:
    real.parent.chmod(0o755)
  assert result.returncode != 0
  assert "can't be written" in result.stderr
  assert "Wrote" not in result.stdout
  assert link.is_symlink()
  assert real.read_text() == "font_size 13\n"


def test_the_config_kitty_already_reads_is_the_one_changed(checkout: Path, tmp_path: Path) -> None:
  # Kitty skips a directory with no kitty.conf in it, even one that comes first.
  existing = _config(tmp_path / "system" / "kitty" / "kitty.conf")
  xdg = tmp_path / "xdg"
  (xdg / "kitty").mkdir(parents=True)
  variables = {"XDG_CONFIG_HOME": str(xdg), "XDG_CONFIG_DIRS": f"{tmp_path}/nowhere:{tmp_path}/system"}
  assert _configure(checkout, tmp_path, "--configure", **variables).returncode == 0
  assert "flower-cursor-shell" in existing.read_text()
  assert not (xdg / "kitty" / "kitty.conf").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Kitty looks in ~/Library/Preferences only on macOS")
def test_a_config_in_library_preferences_is_not_hidden(checkout: Path, tmp_path: Path) -> None:
  existing = _config(tmp_path / "Library" / "Preferences" / "kitty" / "kitty.conf")
  assert _configure(checkout, tmp_path, "--configure").returncode == 0
  assert "flower-cursor-shell" in existing.read_text()
  assert not (tmp_path / ".config" / "kitty" / "kitty.conf").exists()


def test_a_first_config_goes_where_kitty_will_look(checkout: Path, tmp_path: Path) -> None:
  assert _configure(checkout, tmp_path, "--configure").returncode == 0
  assert "flower-cursor-shell" in (tmp_path / ".config" / "kitty" / "kitty.conf").read_text()


@pytest.mark.parametrize("name", ["with a space", "it's here"])
def test_a_path_the_shell_option_would_split_is_quoted(checkout: Path, tmp_path: Path, name: str) -> None:
  moved = tmp_path / name
  checkout.rename(moved)
  assert _configure(moved, tmp_path, "--configure").returncode == 0
  config = (tmp_path / ".config" / "kitty" / "kitty.conf").read_text()
  [line] = [line for line in config.splitlines() if line.startswith("shell ")]
  assert shlex.split(line) == ["shell", f"{moved}/kitty/flower-cursor-shell"]


def test_configuring_again_keeps_the_settings_it_was_not_given(checkout: Path, tmp_path: Path) -> None:
  config = tmp_path / ".config" / "kitty" / "kitty.conf"
  assert _configure(checkout, tmp_path, "--configure", "--species", "poppy").returncode == 0
  text = config.read_text().replace("env FLOWER", "env FLOWER_CURSOR_BUZZ=1\nenv FLOWER")
  config.write_text(text)
  assert _configure(checkout, tmp_path, "--configure").returncode == 0
  assert config.read_text() == text
  assert _configure(checkout, tmp_path, "--configure", "--species", "dahlia").returncode == 0
  assert "poppy" not in config.read_text()
  assert "env FLOWER_CURSOR_SPECIES=dahlia" in config.read_text()
  assert "env FLOWER_CURSOR_BUZZ=1" in config.read_text()
  assert config.read_text().count("shell ") == 1


_BEGIN = "# >>> flower-cursor >>>\n"
_END = "# <<< flower-cursor <<<\n"


def test_a_block_with_no_end_does_not_take_the_users_lines_with_it(checkout: Path, tmp_path: Path) -> None:
  mine = f"font_size 13\n{_BEGIN}shell old\nmap f1 new_tab\n"
  config = _config(tmp_path / ".config" / "kitty" / "kitty.conf", mine)
  for _ in range(2):
    result = _configure(checkout, tmp_path, "--configure")
    assert result.returncode == 0
    assert "no end marker" in result.stderr
    assert config.read_text().startswith(mine + _BEGIN)
    assert config.read_text().count(_END) == 1
  result = _configure(checkout, tmp_path, "--uninstall")
  assert result.returncode == 0
  assert "no end marker" in result.stderr
  assert config.read_text() == mine


def test_uninstalling_does_not_claim_what_it_did_not_do(checkout: Path, tmp_path: Path) -> None:
  mine = f"{_BEGIN}shell old\nmap f1 new_tab\n"
  config = _config(tmp_path / ".config" / "kitty" / "kitty.conf", mine)
  result = _configure(checkout, tmp_path, "--uninstall")
  assert result.returncode == 1
  assert "no end marker" in result.stderr
  assert "Removed" not in result.stdout
  assert config.read_text() == mine


def test_kitty_is_given_a_whole_path(checkout: Path, tmp_path: Path) -> None:
  # Not run from a checkout, so it goes by the variable.
  script = tmp_path / "elsewhere" / "install.sh"
  script.parent.mkdir()
  shutil.copy2(checkout / "install.sh", script)
  env = _environment(tmp_path) | {"FLOWER_CURSOR_DIR": "some/where"}
  _script(tmp_path / "bin" / "uv", "exit 0\n")
  _script(tmp_path / "bin" / "git", "exit 0\n")
  result = subprocess.run(
    ["sh", str(script), "--configure"],
    cwd=tmp_path,
    env=env,
    capture_output=True,
    text=True,
    timeout=20,
    check=False,
  )
  assert result.returncode == 0, result.stderr
  config = (tmp_path / ".config" / "kitty" / "kitty.conf").read_text()
  assert f"shell {tmp_path}/some/where/kitty/flower-cursor-shell\n" in config
