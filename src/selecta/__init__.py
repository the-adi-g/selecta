"""selecta — automate a DJ's Spotify → Soulseek → analyze → tag music pipeline.

The project's runtime identity flows from a single source of truth. The name
lives *structurally* in only two places — this package directory and
``pyproject.toml`` (``[project].name`` + the console-script entry point).
Everything at runtime (CLI name, config/data directories, db and log paths,
log prefixes, service/image names) derives from :data:`APP_NAME`, so renaming
the project is a one-line change rather than a find-and-replace.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, metadata, version

# The import-package name (this directory) is the bootstrap anchor: we look up
# our own distribution metadata from it, so there is no second string literal of
# the project name anywhere in code to keep in sync.
_DIST_NAME = __name__

try:
    APP_NAME: str = metadata(_DIST_NAME)["Name"]
    __version__: str = version(_DIST_NAME)
except PackageNotFoundError:  # running from a source checkout without an install
    APP_NAME = _DIST_NAME
    __version__ = "0.0.0"

def install_hint(extra: str) -> str:
    """The pip command that installs one of our optional extras.

    Centralised so the distribution name in user-facing install advice tracks
    :data:`APP_NAME` instead of being spelled out in every module that raises.
    """
    return f"pip install '{APP_NAME}[{extra}]'"


__all__ = ["APP_NAME", "__version__", "install_hint"]
