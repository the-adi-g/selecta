"""Build the double-click release zips (one for macOS, one for Windows).

    .venv/bin/python scripts/build_release.py

builds the wheel with ``uv build``, exports the locked runtime dependencies as a
constraints file with ``uv export``, and writes ``dist/<app>-mac.zip`` and
``dist/<app>-windows.zip``. Each holds a ``<app>/`` folder with the launcher,
``READ ME FIRST.txt``, ``LICENSE`` and ``app/`` (the wheel and constraints).

The launchers and the read-me are rendered from ``packaging/*.in``. Every name
comes from ``APP_NAME``, so the project name is never spelled here.
"""

from __future__ import annotations

import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

from selecta import APP_NAME

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging"

# The uv the launchers install when a friend has none. Pinned to the uv used to
# build, so a release is tested end to end with the uv it hands out.
UV_VERSION = "0.11.6"

# A fixed timestamp keeps the zips byte-for-byte reproducible.
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
_PLACEHOLDER = re.compile(r"@[A-Z_]+@")


def render(template: str, version: str) -> str:
    """Fill ``@APP_NAME@``, ``@VERSION@`` and ``@UV_VERSION@`` in a template."""
    text = (
        template.replace("@APP_NAME@", APP_NAME)
        .replace("@VERSION@", version)
        .replace("@UV_VERSION@", UV_VERSION)
    )
    leftover = _PLACEHOLDER.search(text)
    if leftover:
        raise ValueError(f"unknown placeholder {leftover.group()} in a packaging template")
    return text


def _crlf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def _add(zf: zipfile.ZipFile, name: str, data: bytes, mode: int = 0o644) -> None:
    """Add a regular file with explicit unix permissions (honoured by Finder)."""
    info = zipfile.ZipInfo(name, date_time=_ZIP_EPOCH)
    info.create_system = 3  # unix: tells unzippers external_attr holds a mode
    info.external_attr = (stat.S_IFREG | mode) << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    zf.writestr(info, data)


def _wheel_prefix(version: str) -> str:
    """The filename prefix a wheel of this version has (PEP 427 name escaping)."""
    return f"{re.sub(r'[-_.]+', '_', APP_NAME).lower()}-{version}-"


def build_release(dist: Path, wheel: Path, constraints: Path, version: str) -> list[Path]:
    """Write both release zips into ``dist`` and return their paths (mac first)."""
    if not wheel.name.lower().startswith(_wheel_prefix(version)):
        raise ValueError(f"{wheel.name} is not the {APP_NAME} {version} wheel")
    dist.mkdir(parents=True, exist_ok=True)
    readme = render((PACKAGING / "READ ME FIRST.txt.in").read_text(encoding="utf-8"), version)
    flavours = [
        # (zip suffix, launcher name, template, line endings)
        ("mac", f"Start {APP_NAME}.command", "start.command.in", False),
        ("windows", f"Start {APP_NAME}.bat", "start.bat.in", True),
    ]
    built: list[Path] = []
    for suffix, launcher, template, windows in flavours:
        script = render((PACKAGING / template).read_text(encoding="utf-8"), version)
        notes = readme
        if windows:  # cmd.exe needs CRLF; Notepad shows it either way
            script, notes = _crlf(script), _crlf(notes)
        out = dist / f"{APP_NAME}-{suffix}.zip"
        top = APP_NAME
        with zipfile.ZipFile(out, "w") as zf:
            _add(zf, f"{top}/{launcher}", script.encode("ascii"), mode=0o755)
            _add(zf, f"{top}/READ ME FIRST.txt", notes.encode("ascii"))
            _add(zf, f"{top}/LICENSE", (ROOT / "LICENSE").read_bytes())
            _add(zf, f"{top}/app/{wheel.name}", wheel.read_bytes())
            _add(zf, f"{top}/app/constraints.txt", constraints.read_bytes())
        built.append(out)
    return built


def _project_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as fh:
        return str(tomllib.load(fh)["project"]["version"])


def _uv(*args: str) -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("uv is needed to build a release: https://docs.astral.sh/uv/")
    done = subprocess.run([uv, *args], cwd=ROOT, check=True, capture_output=True, text=True)
    return done.stdout


def main() -> int:
    version = _project_version()
    found = _uv("--version").split()[1]
    if found != UV_VERSION:
        print(f"warning: building with uv {found}, but the launchers install uv "
              f"{UV_VERSION}; bump UV_VERSION if this uv is the one to ship",
              file=sys.stderr)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        _uv("build", "--wheel", "--out-dir", str(out))
        wheels = sorted(out.glob("*.whl"))
        if len(wheels) != 1:
            raise SystemExit(f"expected one wheel from uv build, got {wheels}")
        constraints = out / "constraints.txt"
        # --no-header: the header records the command line, local paths included.
        # Extras (dev) are left out unless asked for; --no-dev drops dev groups.
        _uv("export", "--locked", "--no-dev", "--no-hashes", "--no-emit-project",
            "--no-header", "--format", "requirements-txt",
            "--output-file", str(constraints))
        zips = build_release(ROOT / "dist", wheels[0], constraints, version)
    for path in zips:
        print(path.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
