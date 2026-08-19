"""The project name exists structurally in two places, never as a literal.

``CLAUDE.md`` golden rule: every *runtime* use of the name (CLI name, config and
data dirs, db/log paths, log prefixes, tag owner, install hints) derives from
:data:`selecta.APP_NAME`. This module is the guard that keeps a stray literal
from creeping back in — it is the rule most likely to regress, because writing
the name out is always the shorter thing to type.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from selecta import APP_NAME, install_hint

SRC = Path(__file__).resolve().parent.parent / "src" / "selecta"

# The bootstrap anchor legitimately spells the name: it derives APP_NAME from
# its own package directory, so the "literal" there is the directory itself.
_EXEMPT = {"__init__.py"}


def _python_files() -> list[Path]:
    return sorted(p for p in SRC.rglob("*.py") if p.name not in _EXEMPT)


def _docstrings(tree: ast.Module) -> set[int]:
    """Line numbers of every docstring node.

    Docstrings are exempt: they reference the *import* package (``:mod:`selecta.db```),
    which is structural — the same name the ``from selecta...`` imports use. The rule
    is about strings that reach the user at runtime.
    """
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        body = getattr(node, "body", None)
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            if isinstance(body[0].value.value, str):
                lines.add(body[0].value.lineno)
    return lines


def test_source_tree_has_python_files() -> None:
    # Guards the guard: a bad glob would make every assertion below vacuous.
    assert len(_python_files()) > 10


@pytest.mark.parametrize("path", _python_files(), ids=lambda p: p.name)
def test_no_hardcoded_app_name_in_string_literals(path: Path) -> None:
    """No module may spell the project name inside a string constant."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    exempt = _docstrings(tree)
    offenders = [
        f"{path.name}:{node.lineno}: {node.value!r}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.lineno not in exempt
        and APP_NAME.lower() in node.value.lower()
    ]
    assert not offenders, (
        "Runtime uses of the project name must derive from APP_NAME "
        f"(see CLAUDE.md): {offenders}"
    )


def test_install_hint_tracks_app_name() -> None:
    assert install_hint("analysis") == f"pip install '{APP_NAME}[analysis]'"


def test_popm_owner_is_the_app_name() -> None:
    """Star ratings are keyed by the app name, so a rename carries them along."""
    from selecta.tag import _POPM_OWNER

    assert _POPM_OWNER == APP_NAME
