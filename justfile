# selecta task runner. `just` with no args runs the full gate.
default: lint typecheck test

# Lint with ruff.
lint:
    ruff check .

# Auto-fix lint issues.
fmt:
    ruff check --fix .

# Type-check with mypy.
typecheck:
    mypy

# Core test suite (excludes heavy native deps).
test:
    pytest -m "not native"

# Full suite including native (ffmpeg/essentia) tests.
test-all:
    pytest

# Run the CLI, e.g. `just run status` or `just run -- --dry-run run`.
run *ARGS:
    selecta {{ARGS}}
