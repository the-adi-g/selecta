"""The test suite's own invariants.

Two things are easy to lose silently as a codebase grows: a new module arriving
with no test file anyone notices, and a heavy native dependency creeping into
the fast core suite. Both are cheap to assert, so they are asserted here.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "selecta"
TESTS = Path(__file__).resolve().parent

# Modules deliberately covered by a shared test file, and by which. Grouping is
# fine — drifting into it by accident is not, so each pairing is written down.
# Importing either of these costs seconds and needs a native install.
_HEAVY_MODULES = ("essentia", "tensorflow")

_COVERED_BY = {
    "analyze/__init__": "test_analyze",
    "analyze/essentia_backend": "test_analyze",
    "analyze/keyfinder_backend": "test_analyze",
    "doctor": "test_doctor_wizard",
    "wizard": "test_doctor_wizard",
    "__init__": "test_app_name",  # APP_NAME and install_hint live there
    "web/runner": "test_web_runner",
    "web/server": "test_web_server",
    "web/__init__": "test_web_runner",  # a lazy re-export shim, nothing of its own
}


def _source_modules() -> list[str]:
    return sorted(
        str(path.relative_to(SRC).with_suffix("")) for path in SRC.rglob("*.py")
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


def test_core_suite_does_not_import_heavy_native_dependencies(
    pytestconfig: pytest.Config,
) -> None:
    """`pytest -m "not native"` must stay fast and work on a bare checkout.

    Module-level imports happen at collection, before any test runs, so this
    catches the realistic way a heavy dependency joins the fast path: someone
    adds `import essentia` at the top of a test file and forgets the marker.

    Only meaningful when native tests are excluded — a full run imports Essentia
    on purpose, and that is what the marker is for.
    """
    if "not native" not in (pytestconfig.getoption("-m") or ""):
        pytest.skip("native tests are selected; they import Essentia by design")
    leaked = [name for name in _HEAVY_MODULES if name in sys.modules]
    assert not leaked, (
        f"{leaked} imported during collection — mark those tests @pytest.mark.native"
    )


def test_the_native_marker_is_registered() -> None:
    """An unregistered marker is silently a no-op under --strict-markers."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    markers = config["tool"]["pytest"]["ini_options"]["markers"]
    assert any(marker.startswith("native:") for marker in markers)
