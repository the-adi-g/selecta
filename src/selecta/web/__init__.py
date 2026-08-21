# SPDX-License-Identifier: AGPL-3.0-or-later
"""Browser front-end: a second renderer over selecta.pipeline.

Nothing here holds pipeline logic. The HTTP layer parses a request, calls the
same functions the CLI calls, and serialises the result — so the two
front-ends cannot disagree about what a step does.
"""

from __future__ import annotations

__all__ = ["JobRunner", "WebApp", "make_server", "new_token"]


def __getattr__(name: str) -> object:
    """Import the server lazily so `import selecta.web` stays cheap."""
    if name in {"WebApp", "make_server", "new_token"}:
        from selecta.web import server

        return getattr(server, name)
    if name == "JobRunner":
        from selecta.web.runner import JobRunner

        return JobRunner
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
