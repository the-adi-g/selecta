"""The release zips a non-coder downloads, and the launchers inside them.

``scripts/build_release.py`` is exercised with a fake wheel, so no ``uv`` build
runs here. The macOS ``.command`` is run for real under bash with a fake ``uv``
(and a fake ``curl`` for the bootstrap path) on ``PATH``: nothing touches the
network or the real home directory. The Windows ``.bat`` can't run here, so its
shape (CRLF, ASCII, a ``pause`` on every failure) is asserted instead.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

from selecta import APP_NAME

ROOT = Path(__file__).resolve().parent.parent
VERSION = "9.8.7"
WHEEL_NAME = f"{APP_NAME}-{VERSION}-py3-none-any.whl"
COMMAND = f"Start {APP_NAME}.command"
BAT = f"Start {APP_NAME}.bat"

posix_only = pytest.mark.skipif(os.name != "posix", reason="runs a bash launcher")
APP_FAILED = (
    f"Something went wrong with {APP_NAME}. "
    f"Send a screenshot of this window to whoever gave you {APP_NAME}."
)


def _load_build_release() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "build_release", ROOT / "scripts" / "build_release.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


br = _load_build_release()


@pytest.fixture
def zips(tmp_path: Path) -> dict[str, Path]:
    src = tmp_path / "src"
    src.mkdir()
    wheel = src / WHEEL_NAME
    wheel.write_bytes(b"not really a wheel")
    constraints = src / "constraints.txt"
    constraints.write_bytes(b"typer==0.27.1\n")
    built = br.build_release(tmp_path / "dist", wheel, constraints, VERSION)
    by_os = {p.name.removeprefix(f"{APP_NAME}-").removesuffix(".zip"): p for p in built}
    assert set(by_os) == {"mac", "windows"}
    return by_os


def _members(path: Path) -> dict[str, zipfile.ZipInfo]:
    with zipfile.ZipFile(path) as zf:
        return {info.filename: info for info in zf.infolist()}


def _read(path: Path, member: str) -> bytes:
    with zipfile.ZipFile(path) as zf:
        return zf.read(member)


def _unzip(path: Path, into: Path) -> Path:
    """Extract like Finder does: unix modes from the zip are applied."""
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            target = Path(zf.extract(info, into))
            mode = (info.external_attr >> 16) & 0o777
            if mode:
                target.chmod(mode)
    return into / APP_NAME


# --- The zips ------------------------------------------------------------


def test_build_writes_one_zip_per_os_into_dist(zips: dict[str, Path], tmp_path: Path) -> None:
    assert zips["mac"] == tmp_path / "dist" / f"{APP_NAME}-mac.zip"
    assert zips["windows"] == tmp_path / "dist" / f"{APP_NAME}-windows.zip"


def test_zip_member_lists_match_exactly(zips: dict[str, Path]) -> None:
    common = {
        f"{APP_NAME}/READ ME FIRST.txt",
        f"{APP_NAME}/LICENSE",
        f"{APP_NAME}/app/{WHEEL_NAME}",
        f"{APP_NAME}/app/constraints.txt",
    }
    assert set(_members(zips["mac"])) == common | {f"{APP_NAME}/{COMMAND}"}
    assert set(_members(zips["windows"])) == common | {f"{APP_NAME}/{BAT}"}


def test_command_is_executable_in_the_zip(zips: dict[str, Path]) -> None:
    members = _members(zips["mac"])
    assert (members[f"{APP_NAME}/{COMMAND}"].external_attr >> 16) & 0o777 == 0o755
    assert (members[f"{APP_NAME}/LICENSE"].external_attr >> 16) & 0o777 == 0o644


def test_payload_is_copied_verbatim(zips: dict[str, Path]) -> None:
    for path in zips.values():
        assert _read(path, f"{APP_NAME}/app/{WHEEL_NAME}") == b"not really a wheel"
        assert _read(path, f"{APP_NAME}/app/constraints.txt") == b"typer==0.27.1\n"
        assert _read(path, f"{APP_NAME}/LICENSE") == (ROOT / "LICENSE").read_bytes()


def test_no_placeholder_survives_rendering(zips: dict[str, Path]) -> None:
    for path in zips.values():
        for name in _members(path):
            if name.endswith((".command", ".bat", ".txt")):
                text = _read(path, name).decode("utf-8")
                assert not re.search(r"@[A-Z_]+@", text), name
                if not name.endswith("constraints.txt"):
                    assert VERSION in text, name


def test_launchers_pin_the_uv_installer(zips: dict[str, Path]) -> None:
    command = _read(zips["mac"], f"{APP_NAME}/{COMMAND}").decode()
    bat = _read(zips["windows"], f"{APP_NAME}/{BAT}").decode()
    assert f"https://astral.sh/uv/{br.UV_VERSION}/install.sh" in command
    assert f"https://astral.sh/uv/{br.UV_VERSION}/install.ps1" in bat


def test_readme_walks_past_the_first_open_warnings(zips: dict[str, Path]) -> None:
    text = _read(zips["mac"], f"{APP_NAME}/READ ME FIRST.txt").decode()
    for needle in ("Open Anyway", "Run anyway", "Spotify Premium", "responsibly",
                   f"uv tool uninstall {APP_NAME}"):
        assert needle in text, needle


def test_windows_files_use_crlf_and_plain_ascii(zips: dict[str, Path]) -> None:
    for member in (BAT, "READ ME FIRST.txt"):
        raw = _read(zips["windows"], f"{APP_NAME}/{member}")
        raw.decode("ascii")  # cmd.exe reads the OEM code page; keep it ASCII
        assert raw.count(b"\n") > 10
        assert raw.count(b"\n") == raw.count(b"\r\n"), member


def test_mac_files_use_lf(zips: dict[str, Path]) -> None:
    for member in (COMMAND, "READ ME FIRST.txt"):
        raw = _read(zips["mac"], f"{APP_NAME}/{member}")
        raw.decode("ascii")
        assert b"\r" not in raw, member


def test_bat_pauses_on_every_failure_path(zips: dict[str, Path]) -> None:
    """Every jump to a failure label lands on a ``pause`` before the window closes."""
    lines = _read(zips["windows"], f"{APP_NAME}/{BAT}").decode().splitlines()
    code = [line for line in lines if not line.lower().startswith("rem")]
    targets = {m.group(1).lower() for line in code
               if (m := re.search(r"\bgoto :?(\w+)", line, re.IGNORECASE))}
    labels = {line[1:].strip().lower(): i for i, line in enumerate(lines)
              if line.startswith(":") and not line.startswith("::")}
    targets.discard("eof")  # `goto :eof` returns from a `call :subroutine`
    assert targets <= set(labels), targets - set(labels)
    failures = {t for t in targets if t not in {"have_uv", "install", "run"}}
    assert failures, "expected failure labels"
    for label in failures:
        tail = [line.strip().lower() for line in lines[labels[label] + 1:]]
        end = next(i for i, line in enumerate(tail) if line.startswith("exit /b"))
        assert "pause" in tail[:end], label


def test_bat_says_what_to_do_when_the_app_fails(zips: dict[str, Path]) -> None:
    lines = _read(zips["windows"], f"{APP_NAME}/{BAT}").decode().splitlines()
    tail = lines[lines.index(":app_failed") + 1:]
    assert tail.index(f"echo {APP_FAILED}") < tail.index("pause")


def test_bat_compares_the_installed_version_field_by_field(zips: dict[str, Path]) -> None:
    """``uv tool list`` prints "<name> v<version>" with LF endings; compare the two
    tokens rather than whole lines with findstr."""
    text = _read(zips["windows"], f"{APP_NAME}/{BAT}").decode()
    assert "findstr" not in text
    assert (
        'for /f "usebackq tokens=1,2" %%A in (`call "%UV%" tool list 2^>nul`) do '
        f'if "%%A"=="{APP_NAME}" if "%%B"=="v{VERSION}" set "INSTALLED=1"'
    ) in text
    assert "if not defined INSTALLED goto install" in text


def test_bat_refuses_anything_but_exactly_one_wheel(zips: dict[str, Path]) -> None:
    text = _read(zips["windows"], f"{APP_NAME}/{BAT}").decode()
    assert "set /a WHEELS+=1" in text
    assert 'if not "%WHEELS%"=="1" goto not_extracted' in text


def test_bat_looks_for_uv_where_its_installer_may_have_put_it(zips: dict[str, Path]) -> None:
    text = _read(zips["windows"], f"{APP_NAME}/{BAT}").decode()
    for place in ("%UV_INSTALL_DIR%\\uv.exe", "%XDG_BIN_HOME%\\uv.exe",
                  "%USERPROFILE%\\.local\\bin\\uv.exe"):
        assert place in text, place


def test_readme_covers_updating_and_both_windows_warnings(zips: dict[str, Path]) -> None:
    text = _read(zips["mac"], f"{APP_NAME}/READ ME FIRST.txt").decode()
    for needle in ("Windows protected your PC", "Security Warning", "uv cache clean",
                   "uv python uninstall --all", f"Close the old {APP_NAME} window"):
        assert needle in text, needle


def test_build_refuses_a_wheel_of_another_version(tmp_path: Path) -> None:
    wheel = tmp_path / f"{APP_NAME}-1.0.0-py3-none-any.whl"
    wheel.write_bytes(b"x")
    (tmp_path / "c.txt").write_text("")
    with pytest.raises(ValueError, match="1.0.0"):
        br.build_release(tmp_path / "dist", wheel, tmp_path / "c.txt", VERSION)


@posix_only
@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_command_is_valid_bash(zips: dict[str, Path], tmp_path: Path) -> None:
    folder = _unzip(zips["mac"], tmp_path / "x")
    result = subprocess.run(["bash", "-n", str(folder / COMMAND)], capture_output=True)
    assert result.returncode == 0, result.stderr


# --- Running the .command (Review Focus 1) --------------------------------

FAKE_UV = """#!/bin/bash
# Fake uv: logs every call; installing drops a fake app that prints "started".
echo "$*" >> "$FAKE_LOG"
case "$1 $2" in
  "tool list")
    if [ -n "${FAKE_INSTALLED:-}" ]; then printf '%s\\n- @APP@\\n' "$FAKE_INSTALLED"; fi
    exit 0 ;;
  "tool dir")
    if [ -n "${FAKE_DIR_FAILS:-}" ]; then echo "error: broken tool dir" >&2; exit 2; fi
    echo "$HOME/.local/bin"; exit 0 ;;
  "tool install")
    if [ -n "${FAKE_INSTALL_FAILS:-}" ]; then echo "error: no network" >&2; exit 2; fi
    app="$HOME/.local/bin/@APP@"
    mkdir -p "$HOME/.local/bin"
    printf '#!/bin/bash\\necho started "$@"\\nexit ${FAKE_APP_EXIT:-0}\\n' > "$app"
    chmod +x "$app"
    exit 0 ;;
esac
echo "unexpected: $*" >&2
exit 3
"""

FAKE_CURL = """#!/bin/bash
# Fake curl: "downloads" an installer that copies the fake uv into ~/.local/bin.
echo "curl $*" >> "$FAKE_LOG"
cat <<'EOF'
echo "installer UV_NO_MODIFY_PATH=$UV_NO_MODIFY_PATH" >> "$FAKE_LOG"
mkdir -p "$HOME/.local/bin"
cp "$FAKE_UV_SOURCE" "$HOME/.local/bin/uv"
chmod +x "$HOME/.local/bin/uv"
EOF
"""


def _run_pressing_one_key(
    argv: list[str], env: dict[str, str], cwd: Path, out: Path
) -> tuple[int, str]:
    """Run like a person would: one key press is available, and stdin stays open.

    A second wait for a key, or a wait nobody can see, then hangs, and the
    timeout turns that hang into a test failure.
    """
    with out.open("w") as sink:
        proc = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.PIPE,
                                stdout=sink, stderr=subprocess.STDOUT)
        assert proc.stdin is not None
        proc.stdin.write(b"x")
        proc.stdin.flush()
        try:
            code = proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            pytest.fail(f"launcher hung waiting for a key:\n{out.read_text(encoding='utf-8')}")
        finally:
            proc.stdin.close()
    return code, out.read_text(encoding="utf-8")


# Everything the launcher, the fakes and the fake installer call. PATH holds
# only links to these, so a real uv (say /usr/bin/uv) can never be reached.
_TOOLS = ("dirname", "awk", "env", "sh", "mkdir", "cp", "chmod", "cat")
_SYSTEM_PATH = "/usr/bin:/bin"


class Launch:
    """An unzipped mac release in a hostile path, plus a sandboxed HOME."""

    def __init__(self, zip_path: Path, tmp: Path) -> None:
        self.folder = _unzip(zip_path, tmp / "my músic (1)")
        self.home = tmp / "home"
        self.home.mkdir()
        self.fakebin = tmp / "fakebin"
        self.fakebin.mkdir()
        self.log = tmp / "calls.log"
        self.uv_source = tmp / "uv-source" / "uv"
        self.uv_source.parent.mkdir()
        self.uv_source.write_text(FAKE_UV.replace("@APP@", APP_NAME))
        self.uv_source.chmod(0o755)
        curl = self.fakebin / "curl"
        curl.write_text(FAKE_CURL)
        curl.chmod(0o755)
        for tool in _TOOLS:
            found = shutil.which(tool, path=_SYSTEM_PATH)
            if found is None:
                pytest.skip(f"needs {tool}")
            (self.fakebin / tool).symlink_to(found)

    def put_uv_on_path(self) -> None:
        shutil.copy(self.uv_source, self.fakebin / "uv")

    def _env(self, env: dict[str, str]) -> dict[str, str]:
        return {
            "PATH": str(self.fakebin),
            "HOME": str(self.home),
            "FAKE_LOG": str(self.log),
            "FAKE_UV_SOURCE": str(self.uv_source),
            **env,
        }

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.folder / COMMAND)],  # run directly: the exec bit must survive
            env=self._env(env), cwd=self.home, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=60,
        )

    def run_pressing_one_key(self, **env: str) -> tuple[int, str]:
        return _run_pressing_one_key(
            [str(self.folder / COMMAND)], self._env(env), self.home,
            self.home.parent / "stdout.txt",
        )

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []


@pytest.fixture
def launch(zips: dict[str, Path], tmp_path: Path) -> Launch:
    return Launch(zips["mac"], tmp_path)


@posix_only
def test_first_launch_installs_from_the_bundled_wheel_and_starts(launch: Launch) -> None:
    launch.put_uv_on_path()
    result = launch.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "started app" in result.stdout
    installs = [c for c in launch.calls() if c.startswith("tool install")]
    assert len(installs) == 1
    assert "-c app/constraints.txt" in installs[0]
    assert f"app/{WHEEL_NAME}" in installs[0]
    assert "--python 3.12" in installs[0]
    assert "--force" in installs[0]


@posix_only
def test_same_version_already_installed_skips_the_install(launch: Launch) -> None:
    launch.put_uv_on_path()
    assert launch.run().returncode == 0
    launch.log.unlink()
    result = launch.run(FAKE_INSTALLED=f"{APP_NAME} v{VERSION}")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "started app" in result.stdout
    assert not [c for c in launch.calls() if c.startswith("tool install")]


@posix_only
def test_other_version_installed_is_replaced(launch: Launch) -> None:
    launch.put_uv_on_path()
    assert launch.run().returncode == 0
    launch.log.unlink()
    result = launch.run(FAKE_INSTALLED=f"{APP_NAME} v0.0.1")
    assert result.returncode == 0
    assert [c for c in launch.calls() if c.startswith("tool install")]


@posix_only
def test_missing_uv_is_installed_user_local_without_touching_path(launch: Launch) -> None:
    result = launch.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "started app" in result.stdout
    calls = launch.calls()
    assert any(f"https://astral.sh/uv/{br.UV_VERSION}/install.sh" in c for c in calls)
    assert "installer UV_NO_MODIFY_PATH=1" in calls
    assert (launch.home / ".local" / "bin" / "uv").exists()


@posix_only
def test_failed_setup_says_so_plainly_and_waits(launch: Launch) -> None:
    launch.put_uv_on_path()
    result = launch.run(FAKE_INSTALL_FAILS="1")
    assert result.returncode != 0
    assert "started" not in result.stdout
    assert (
        f"Something went wrong setting up {APP_NAME}. Send a screenshot of this window "
        f"to whoever gave you {APP_NAME}." in result.stdout
    )
    assert "Press any key" in result.stdout


@posix_only
def test_failure_inside_a_command_substitution_shows_once_and_does_not_hang(
    launch: Launch,
) -> None:
    launch.put_uv_on_path()
    code, output = launch.run_pressing_one_key(FAKE_DIR_FAILS="1")
    assert code != 0
    assert output.count("Something went wrong setting up") == 1, output
    assert output.count("Press any key") == 1, output
    assert "started" not in output


@posix_only
def test_error_handler_inside_a_subshell_leaves_the_message_to_the_script(
    zips: dict[str, Path], tmp_path: Path
) -> None:
    """With ``set -E`` the ERR trap also runs inside ``$(...)``: its message would
    be captured, invisible, and it would eat the key press meant for the visible
    one. Probe the launcher's own error handling with a step that fails there."""
    text = _read(zips["mac"], f"{APP_NAME}/{COMMAND}").decode()
    marker = "trap fail ERR\n"
    probe = tmp_path / "probe.sh"
    probe.write_text(
        text[: text.index(marker) + len(marker)]
        + 'step() { false; echo output; }\nresult="$(step)"\necho "reached $result"\n'
    )
    code, output = _run_pressing_one_key(
        ["/bin/bash", str(probe)], {"PATH": _SYSTEM_PATH}, tmp_path, tmp_path / "out.txt"
    )
    assert code != 0
    assert output.count("Something went wrong setting up") == 1, output
    assert output.count("Press any key") == 1, output
    assert "reached" not in output


@posix_only
@pytest.mark.parametrize("wheels", [0, 2])
def test_not_exactly_one_wheel_asks_for_a_fresh_unzip(launch: Launch, wheels: int) -> None:
    launch.put_uv_on_path()
    app_dir = launch.folder / "app"
    (app_dir / WHEEL_NAME).unlink()
    for n in range(wheels):
        (app_dir / f"{APP_NAME}-{n}.0.0-py3-none-any.whl").write_bytes(b"x")
    result = launch.run()
    assert result.returncode != 0
    assert "unzip" in result.stdout.lower()
    assert "Press any key" in result.stdout
    assert not [c for c in launch.calls() if c.startswith("tool install")]


@posix_only
@pytest.mark.parametrize("where", ["UV_INSTALL_DIR", "XDG_BIN_HOME", "XDG_DATA_HOME"])
def test_uv_is_found_where_its_installer_may_have_put_it(
    launch: Launch, tmp_path: Path, where: str
) -> None:
    custom = tmp_path / "custom"
    bin_dir = custom.parent / "bin" if where == "XDG_DATA_HOME" else custom
    custom.mkdir()
    bin_dir.mkdir(exist_ok=True)
    shutil.copy(launch.uv_source, bin_dir / "uv")
    result = launch.run(**{where: str(custom)})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "started app" in result.stdout
    assert not [c for c in launch.calls() if c.startswith("curl")]


@posix_only
def test_app_error_keeps_the_window_open(launch: Launch) -> None:
    """The app prints its own plain sentence (e.g. port taken); don't let it vanish."""
    launch.put_uv_on_path()
    result = launch.run(FAKE_APP_EXIT="1")
    assert result.returncode == 1
    assert "started app" in result.stdout
    assert "Something went wrong setting up" not in result.stdout
    said = result.stdout.index(APP_FAILED)
    assert said < result.stdout.index("Press any key")


@posix_only
def test_launch_from_inside_an_unextracted_folder_is_explained(launch: Launch) -> None:
    launch.put_uv_on_path()
    shutil.rmtree(launch.folder / "app")
    result = launch.run()
    assert result.returncode != 0
    assert "unzip" in result.stdout.lower()
    assert "Press any key" in result.stdout


def test_release_files_spell_no_app_name() -> None:
    """Same rule as src/: every name derives from APP_NAME (imports are structural)."""
    script = ROOT / "scripts" / "build_release.py"
    tree = ast.parse(script.read_text(encoding="utf-8"))
    literals = [node.value for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    assert not [s for s in literals if APP_NAME.lower() in s.lower()]
    templates = sorted((ROOT / "packaging").iterdir())
    assert len(templates) == 3
    for path in templates:
        assert APP_NAME.lower() not in path.read_text(encoding="utf-8").lower(), path
        assert APP_NAME.lower() not in path.name.lower(), path


def test_zip_entries_are_unix_regular_files(zips: dict[str, Path]) -> None:
    """create_system=3 is what makes Archive Utility honour the modes."""
    for path in zips.values():
        for info in _members(path).values():
            assert info.create_system == 3
            assert stat.S_ISREG(info.external_attr >> 16)


def test_release_workflow_pins_the_uv_the_zips_ship():
    """The CI uv must be the one build_release.py checks for, or the build aborts."""
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    pinned = re.findall(r'^\s*version:\s*"([^"]+)"', workflow, re.MULTILINE)
    assert pinned == [_load_build_release().UV_VERSION]


def test_release_workflow_is_read_only_except_where_it_publishes() -> None:
    import yaml

    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    )
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    assert "permissions" not in jobs["test"]
    assert jobs["release"]["permissions"] == {"contents": "write"}


def test_release_publishes_exactly_the_two_zips() -> None:
    import yaml

    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    )
    publish = next(s for s in workflow["jobs"]["release"]["steps"]
                   if s.get("name") == "Publish the release")["run"]
    check = publish.index('if [ "${#zips[@]}" -ne 2 ]; then')
    assert check < publish.index("exit 1") < publish.index("gh release create")
    assert 'gh release create "$GITHUB_REF_NAME" "${zips[@]}" --generate-notes' in publish
