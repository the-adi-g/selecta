"""The test suite's own invariants.

A new module arriving with no test file anyone notices is easy to miss as a
codebase grows. It is cheap to assert, so it is asserted here.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "selecta"
TESTS = Path(__file__).resolve().parent

# Modules deliberately covered by a shared test file, and by which. Grouping is
# fine — drifting into it by accident is not, so each pairing is written down.
_COVERED_BY = {
    "doctor": "test_doctor_wizard",
    "wizard": "test_doctor_wizard",
    "__init__": "test_app_name",  # APP_NAME and install_hint live there
    "web/runner": "test_web_runner",
    "web/server": "test_web_server",
    "web/setup_api": "test_web_setup",
    "web/launch": "test_web_launch",
    "web/__init__": "test_web_runner",  # a lazy re-export shim, nothing of its own
}


def _source_modules() -> list[str]:
    return sorted(
        path.relative_to(SRC).with_suffix("").as_posix() for path in SRC.rglob("*.py")
    )


def test_every_source_module_has_a_test_module() -> None:
    """A new module must arrive with tests, or an explicit note saying where."""
    missing = [
        module
        for module in _source_modules()
        if not (TESTS / f"test_{Path(module).name}.py").exists()
        and module not in _COVERED_BY
    ]
    assert not missing, f"no test module for: {missing}"


def test_the_shared_coverage_table_is_accurate() -> None:
    """Stale entries would hide a module that really has lost its tests."""
    for module, test_module in _COVERED_BY.items():
        assert (SRC / f"{module}.py").exists(), f"{module} no longer exists"
        assert (TESTS / f"{test_module}.py").exists(), f"{test_module} no longer exists"


def test_the_native_marker_is_registered() -> None:
    """An unregistered marker is silently a no-op under --strict-markers."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    markers = config["tool"]["pytest"]["ini_options"]["markers"]
    assert any(marker.startswith("native:") for marker in markers)
