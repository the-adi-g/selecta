# SPDX-License-Identifier: AGPL-3.0-or-later
"""The ``selecta`` command-line interface."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from selecta import APP_NAME, __version__
from selecta.config import (
    AppPaths,
    ConfigError,
    Settings,
    WatchlistEntry,
    load_secrets,
    load_settings,
    load_watchlist,
    resolve_paths,
)
from selecta.db import Database, SchemaError, TrackStatus
from selecta.library import DedupResult, IngestSummary
from selecta.locking import AlreadyRunning, pipeline_lock
from selecta.pipeline import (
    PipelineContext,
    SkipReason,
    SyncStep,
    dedup_step,
    ingest_step,
    sync_step,
)

app = typer.Typer(
    name=APP_NAME,
    help=(
        f"{APP_NAME} — build a tidy, deduplicated local music library from your "
        "Spotify playlists.\n\n"
        f"New here? Run '{APP_NAME} guide' for a walkthrough, "
        f"or jump in with '{APP_NAME} init'."
    ),
    no_args_is_help=True,
    add_completion=False,
)
console = Console()
_log = logging.getLogger(APP_NAME)


@dataclass
class AppContext:
    paths: AppPaths
    verbose: bool


# A scheduled run every few hours writes a line per track forever, so the log
# is capped rather than left to fill the disk.
_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_BACKUPS = 3


_LOG_FORMAT = f"%(asctime)s {APP_NAME} %(levelname)s %(message)s"


class _OneLineFormatter(logging.Formatter):
    """The console (the launcher window) gets one line per record: the message
    plus the exception's first line, never a traceback, which a non-coder
    reads as a crash. File handlers keep the full traceback."""

    def format(self, record: logging.LogRecord) -> str:
        saved = record.exc_info, record.exc_text, record.stack_info
        record.exc_info, record.exc_text, record.stack_info = None, None, None
        try:
            line = super().format(record)
        finally:
            record.exc_info, record.exc_text, record.stack_info = saved
        exc = saved[0][1] if saved[0] else None
        if exc is not None:
            first = next(iter(str(exc).splitlines()), "")
            line += f" ({type(exc).__name__}: {first})" if first else f" ({type(exc).__name__})"
        return line


def _configure_logging(verbose: bool, log_file: Path | None) -> None:
    console = logging.StreamHandler()
    console.setFormatter(_OneLineFormatter(_LOG_FORMAT))
    handlers: list[logging.Handler] = [console]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                log_file, maxBytes=_LOG_MAX_BYTES, backupCount=_LOG_BACKUPS, encoding="utf-8"
            )
        )
    # basicConfig gives the format only to handlers without a formatter: here,
    # the file handler, which keeps full tracebacks.
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=_LOG_FORMAT,
        handlers=handlers,
        force=True,
    )


@app.callback()
def main(
    ctx: typer.Context,
    config: Annotated[
        Path | None, typer.Option("--config", help="Config directory (settings/watchlist/.env).")
    ] = None,
    data: Annotated[
        Path | None, typer.Option("--data", help="Data directory (db, bin, logs).")
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
    log_file: Annotated[
        Path | None, typer.Option("--log-file", help="Also write logs to this file.")
    ] = None,
) -> None:
    """Root callback: resolve paths and configure logging once."""
    _configure_logging(verbose, log_file)
    ctx.obj = AppContext(paths=resolve_paths(config, data), verbose=verbose)


# --- Helpers ------------------------------------------------------------


def _ctx(ctx: typer.Context) -> AppContext:
    obj = ctx.obj
    assert isinstance(obj, AppContext)
    return obj


def _settings(app_ctx: AppContext) -> Settings:
    if not app_ctx.paths.settings_file.exists():
        console.print(
            f"[yellow]No config found[/yellow] at {app_ctx.paths.settings_file}.\n"
            f"Run [bold]{APP_NAME} init[/bold] to set things up (takes a minute)."
        )
        raise typer.Exit(code=2)
    try:
        return load_settings(app_ctx.paths.config_dir)
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red]\n{exc}")
        console.print(
            f"Fix {app_ctx.paths.settings_file}, or re-run [bold]{APP_NAME} init[/bold]."
        )
        raise typer.Exit(code=2) from exc


@contextmanager
def _open_db(app_ctx: AppContext) -> Iterator[Database]:
    try:
        db = Database.open(app_ctx.paths.db_path)
    except SchemaError as exc:
        console.print(f"[red]{exc}[/red]\n  ({app_ctx.paths.db_path})")
        raise typer.Exit(code=2) from None
    with db:
        yield db


@contextmanager
def _exclusive(app_ctx: AppContext) -> Iterator[None]:
    """Refuse to start when another run — CLI or browser — already holds the lock."""
    try:
        with pipeline_lock(app_ctx.paths):
            yield
    except AlreadyRunning as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from None


def _context(app_ctx: AppContext, settings: Settings) -> PipelineContext:
    return PipelineContext(
        paths=app_ctx.paths,
        settings=settings,
        secrets=load_secrets(app_ctx.paths.env_file),
        watchlist=load_watchlist(app_ctx.paths.config_dir),
    )


# --- Commands -----------------------------------------------------------


@app.command()
def version() -> None:
    """Print the installed version."""
    typer.echo(f"{APP_NAME} {__version__}")


@app.command()
def guide() -> None:
    """A hands-on walkthrough: setup, watching playlists, running."""
    from rich.markdown import Markdown

    console.print(
        Markdown(
            f"""
# {APP_NAME} — how it works

You give it Spotify playlists. Every `run` reads them from the Spotify API,
works out which tracks you don't have yet (matching on Spotify id, ISRC, then
artist + title), downloads exactly those from Soulseek with sockseek, tags
each file with Spotify's metadata, and files it into one library folder.

## 1. First-time setup

- `{APP_NAME} init` — library path, formats, Soulseek + Spotify credentials.
- `{APP_NAME} spotify-auth` — one browser login so playlists can be read.
- `{APP_NAME} doctor` — checks everything and says how to fix what's missing.
- Or Docker: `./setup.sh` in the repo does all of it in a container.

## 2. Watch playlists

- `{APP_NAME} add <spotify playlist url>` — keep this playlist downloaded.
- `{APP_NAME} enqueue <spotify track url | "artist - title">` — one track,
  resolved through Spotify, downloaded on the next run.
- `{APP_NAME} unwatch <url | name>` — stop following a playlist.

## 3. Run

- `{APP_NAME} run` — poll, download what's missing, tag, dedup.
- `{APP_NAME} sync --source <name>` — just one playlist, right now.
- `{APP_NAME} status` — counts, and what Soulseek couldn't find.
- `{APP_NAME} history --since 7d` — what arrived, left, or was replaced.
- `{APP_NAME} prune` — delete files for tracks every playlist dropped
  (asks first; never touches what you enqueued by hand).

{APP_NAME} only ever touches files it downloaded. Anything else you keep in the
library folder is ignored. Delete one of its files and it is downloaded again,
for as long as a playlist still lists it.

## When something breaks

- `{APP_NAME} doctor` first; `docs/troubleshooting.md` second.
- Need a sockseek option we don't expose? Add it to `sync.extra_args` in
  `settings.yaml` (e.g. `--fast-search`) — it is passed to every download.
"""
        )
    )


@app.command()
def init(ctx: typer.Context) -> None:
    """Interactive first-run setup: write settings.yaml, watchlist.yaml, .env."""
    from rich.panel import Panel

    from selecta.wizard import WizardIO, run_wizard

    app_ctx = _ctx(ctx)
    io = WizardIO(
        ask=lambda prompt, default: typer.prompt(prompt, default=default),
        ask_secret=lambda prompt: typer.prompt(prompt, hide_input=True, default=""),
        confirm=lambda prompt, default: typer.confirm(prompt, default=default),
        say=lambda message: console.print(f"[dim]{message}[/dim]"),
    )
    settings = run_wizard(app_ctx.paths, io)
    _provision_downloader(app_ctx, settings)
    _remind_missing(app_ctx, settings)

    paths = app_ctx.paths
    console.print(
        Panel.fit(
            f"[green]Setup complete![/green]\n\n"
            f"  settings  {paths.settings_file}\n"
            f"  watchlist {paths.watchlist_file}\n"
            f"  secrets   {paths.env_file}  [dim](keep private)[/dim]\n"
            f"  library   {settings.library.path}\n\n"
            f"[bold]Next steps[/bold]\n"
            f"  1. [bold]{APP_NAME} spotify-auth[/bold]      one-time Spotify login\n"
            f"  2. [bold]{APP_NAME} add <playlist url>[/bold] watch a playlist\n"
            f"  3. [bold]{APP_NAME} run[/bold]               download what's missing",
            title=f"{APP_NAME} init",
        )
    )


@app.command()
def doctor(ctx: typer.Context) -> None:
    """Probe the environment and report what's OK vs missing."""
    from selecta.doctor import all_required_ok, run_checks

    app_ctx = _ctx(ctx)
    try:
        settings: Settings | None = load_settings(app_ctx.paths.config_dir)
    except ConfigError:
        settings = None  # doctor still runs without a valid config

    # Doctor heals what it can: the downloader is ours to provision.
    _provision_downloader(app_ctx, settings)
    results = run_checks(app_ctx.paths, settings, secrets=load_secrets(app_ctx.paths.env_file))

    table = Table(title=f"{APP_NAME} doctor")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Fix")
    for r in results:
        mark = "[green]ok[/green]" if r.ok else "[red]MISSING[/red]"
        req = "" if r.required else " (optional)"
        table.add_row(f"{escape(r.name)}{req}", mark, "" if r.ok else escape(r.fix))
    console.print(table)

    if settings is None:
        console.print(
            f"[yellow]No config yet.[/yellow] Run [bold]{APP_NAME} init[/bold] to create one "
            "(the library-writable check is skipped until then)."
        )
    if not all_required_ok(results):
        console.print(
            "[red]Some required pieces are missing.[/red] "
            "Fix the ones marked MISSING above, then re-run doctor."
        )
        raise typer.Exit(code=1)
    console.print(
        f"[green]All required checks passed — you're ready.[/green] "
        f"Try [bold]{APP_NAME} run[/bold]."
    )


def _remind_missing(app_ctx: AppContext, settings: Settings | None) -> None:
    """Post-init nudge: list anything doctor would flag, with the exact fix."""
    from selecta.doctor import run_checks

    results = run_checks(app_ctx.paths, settings, secrets=load_secrets(app_ctx.paths.env_file))
    missing = [r for r in results if not r.ok]
    if not missing:
        console.print("[green]Environment check: everything's in place.[/green]")
        return
    console.print("\n[yellow]Still missing[/yellow]:")
    for r in missing:
        req = "[red]required[/red]" if r.required else "[dim]optional[/dim]"
        console.print(f"  • {r.name} ({req}) — {r.detail}\n    fix: {escape(r.fix)}")
    console.print(f"[dim]Re-check anytime with '{APP_NAME} doctor'.[/dim]")


def _provision_downloader(app_ctx: AppContext, settings: Settings | None) -> None:
    """Fetch the pinned sockseek binary if it's missing; degrade to a warning."""
    from selecta.sync import SLDL_RELEASE, SldlError, ensure_sldl, installed_binary_path

    release = (settings.sync.sldl_release if settings else None) or SLDL_RELEASE
    try:
        if installed_binary_path(app_ctx.paths.bin_dir, release).exists():
            return
        with console.status("Fetching the sockseek downloader…"):
            ensure_sldl(app_ctx.paths.bin_dir, release=release)
        console.print("[green]Fetched[/green] the sockseek downloader.")
    except SldlError as exc:
        console.print(
            f"[yellow]Couldn't fetch sockseek now[/yellow] ({exc}); "
            "it will be retried on the first sync."
        )


@app.command()
def add(
    ctx: typer.Context,
    source: Annotated[str, typer.Argument(help="Spotify playlist URL or URI to watch.")],
    name: Annotated[str | None, typer.Option(help="Friendly name for the playlist.")] = None,
) -> None:
    """Watch a Spotify playlist: it is re-read and kept downloaded on every run."""
    from selecta.sources import SourceError, add_source

    app_ctx = _ctx(ctx)
    try:
        added = add_source(app_ctx.paths.config_dir, source, name=name)
    except SourceError as exc:
        console.print(f"[red]{exc}[/red]")
        console.print(f'  For one track: [bold]{APP_NAME} enqueue "{source}"[/bold]')
        raise typer.Exit(code=2) from None
    console.print(
        f"[green]Watching[/green] {added.source} ({added.total} playlist(s) in total).\n"
        f"Next: [bold]{APP_NAME} sync --source {source}[/bold] to fetch it now."
    )


@app.command()
def unwatch(
    ctx: typer.Context,
    source: Annotated[str, typer.Argument(help="Watched playlist URL, or its name.")],
) -> None:
    """Stop watching a playlist and mark its tracks as removed from it.

    Polling skips playlists that fail to read (a deleted playlist 404s exactly
    like an outage), so retiring one is an explicit act: unwatch it, then run
    ``prune`` if you also want the files gone.
    """
    from selecta.sources import SourceError, unwatch_source

    app_ctx = _ctx(ctx)
    with _open_db(app_ctx) as db:
        try:
            result = unwatch_source(db, app_ctx.paths.config_dir, source)
        except SourceError as exc:
            console.print(f"[red]Unknown source:[/red] {exc}")
            raise typer.Exit(code=2) from None
    if result.removed_from_watchlist:
        console.print(f"[green]Unwatched[/green] {result.source}.")
    if result.display is None:
        console.print("Never polled — no playlist memberships to mark.")
        return
    console.print(
        f"Marked {result.marked} track(s) as removed from '{result.display.strip()}'. "
        f"Files stay on disk — run [bold]{APP_NAME} prune[/bold] to delete the ones "
        "no other playlist still lists."
    )


@app.command()
def enqueue(
    ctx: typer.Context,
    request: Annotated[
        str, typer.Argument(help="Spotify track URL, or 'artist - title' to look up.")
    ],
) -> None:
    """Want one track; it is looked up on Spotify and downloads on the next run."""
    from selecta.catalog import enqueue as enqueue_track
    from selecta.spotify import SpotifyError, connect

    app_ctx = _ctx(ctx)
    try:
        api = connect(load_secrets(app_ctx.paths.env_file))
        with _open_db(app_ctx) as db:
            result = enqueue_track(db, request, api)
    except SpotifyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from None
    if result.outcome == "duplicate":
        console.print(f"[yellow]Already have it:[/yellow] {result.track.label}")
    else:
        console.print(f"[green]Queued[/green] {result.track.label}. It downloads on the next run.")


# --- Renderers ----------------------------------------------------------


def _render_sync(result: SyncStep, ctx: PipelineContext) -> None:
    if result.reconcile.requeued:
        console.print(
            f"[yellow]{len(result.reconcile.requeued)} file(s) went missing[/yellow] — "
            "downloading them again."
        )
    if result.poll_skipped is SkipReason.EMPTY_WATCHLIST:
        console.print(f"Watchlist is empty. Add a playlist with [bold]{APP_NAME} add[/bold].")
    elif result.poll_skipped is SkipReason.NO_SPOTIFY:
        console.print(f"[red]Can't read Spotify:[/red] {result.poll_error}")
    elif result.poll is not None:
        poll = result.poll
        skipped = f", [yellow]{poll.skipped} unreadable[/yellow]" if poll.skipped else ""
        console.print(
            f"[green]Polled[/green] {poll.playlists} playlist(s): {poll.new} new, "
            f"{poll.matched} already had, {poll.removed} removed{skipped}."
        )
    if result.download_skipped is SkipReason.NO_SOULSEEK_CREDENTIALS:
        console.print(
            "[red]Soulseek credentials missing[/red] — set SLSK_USER and SLSK_PASS in "
            f"{ctx.paths.env_file} (downloads are skipped until then)."
        )
    elif result.download is not None:
        dl = result.download
        message = f"[green]Downloaded[/green] {dl.downloaded}, missed {dl.missed}"
        if dl.duplicates:
            message += f", {dl.duplicates} identical to a file already owned"
        if dl.process_rc:
            message += f" [yellow](sockseek exited {dl.process_rc})[/yellow]"
        console.print(message + ".")
    if result.ingest is not None:
        _render_ingest(result.ingest)


def _render_ingest(summary: IngestSummary) -> None:
    if summary.placed or summary.failed:
        console.print(f"[green]Placed[/green] {summary.placed} file(s), {summary.failed} failed.")
    for label, message in summary.failures:
        console.print(f"  [red]•[/red] {escape(label)}: {escape(message)}")


def _render_dedup(result: DedupResult) -> None:
    console.print(f"[green]Dedup:[/green] {len(result.kept)} kept, removed {len(result.removed)}.")


def _select_entries(entries: list[WatchlistEntry], source: str) -> list[WatchlistEntry]:
    """The watchlist entries matching ``source`` by URL or friendly name."""
    wanted = source.strip()
    needle = wanted.lower()
    chosen = [e for e in entries if e.source == wanted or (e.name or "").strip().lower() == needle]
    if not chosen:
        console.print(f"[red]Not a watched playlist:[/red] {source!r}. Watching:")
        for e in entries:
            console.print(f"  • {e.source}" + (f"  ({e.name})" if e.name else ""))
        raise typer.Exit(code=2)
    return chosen


@app.command()
def sync(
    ctx: typer.Context,
    source: Annotated[
        str | None,
        typer.Option("--source", "-s", help="Sync only this playlist (URL or friendly name)."),
    ] = None,
) -> None:
    """Poll the playlists, download what's missing, tag and place it.

    ``--source`` polls just one playlist, so one you just added can be fetched
    without re-reading every other.
    """
    app_ctx = _ctx(ctx)
    pipeline_ctx = _context(app_ctx, _settings(app_ctx))
    if source is not None:
        chosen = _select_entries(pipeline_ctx.watchlist.entries, source)
        pipeline_ctx = replace(
            pipeline_ctx,
            watchlist=pipeline_ctx.watchlist.model_copy(update={"entries": chosen}),
        )
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        _render_sync(sync_step(db, pipeline_ctx), pipeline_ctx)


@app.command()
def ingest(ctx: typer.Context) -> None:
    """Tag and place already-downloaded files, without polling or downloading.

    How you resume after stopping a run mid-download: no network, idempotent.
    """
    app_ctx = _ctx(ctx)
    pipeline_ctx = _context(app_ctx, _settings(app_ctx))
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        summary = ingest_step(db, pipeline_ctx)
    if not (summary.placed or summary.failed):
        console.print("Nothing waiting to be placed.")
    _render_ingest(summary)


@app.command()
def dedup(ctx: typer.Context) -> None:
    """Collapse duplicate recordings, keeping the best (lossless) copy."""
    app_ctx = _ctx(ctx)
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        _render_dedup(dedup_step(db))


@app.command(name="run")
def run_all(ctx: typer.Context) -> None:
    """Everything: sync every playlist, then dedup. What the scheduler calls."""
    console.rule(f"{APP_NAME} run")
    app_ctx = _ctx(ctx)
    pipeline_ctx = _context(app_ctx, _settings(app_ctx))
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        _render_sync(sync_step(db, pipeline_ctx), pipeline_ctx)
        _render_dedup(dedup_step(db))


def _make_dispatch(app_ctx: AppContext) -> Callable[[str], None]:
    """The browser's job runner: run one step, or the whole chain, like the CLI.

    Settings are read per job, not at startup, so the server can start before
    setup has written them — and picks up any change made since.
    """

    def _dispatch(step: str) -> None:
        if not app_ctx.paths.settings_file.exists():
            raise RuntimeError(f"{APP_NAME} isn't set up yet. Finish setting up first.")
        try:
            settings = load_settings(app_ctx.paths.config_dir)
        except ConfigError as exc:
            _log.error("%s", exc)  # the details, for the log pane
            raise RuntimeError(
                f"Your settings file has a mistake in it ({app_ctx.paths.settings_file}). "
                "Fix or delete it, then try again."
            ) from exc
        pipeline_ctx = _context(app_ctx, settings)
        with Database.open(app_ctx.paths.db_path) as db:
            if step in {"run", "sync"}:
                sync_step(db, pipeline_ctx)
            if step == "ingest":
                ingest_step(db, pipeline_ctx)
            if step in {"run", "dedup"}:
                dedup_step(db)

    return _dispatch


@app.command()
def serve(
    ctx: typer.Context,
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8765,
    open_browser: Annotated[
        bool, typer.Option("--open/--no-open", help="Open a browser window.")
    ] = False,
) -> None:
    """Serve the browser UI on 127.0.0.1.

    Reads the same settings and database as the CLI and shares the pipeline
    lock. Endpoints that change state require the token in the printed URL.
    Starts without settings too: the page then walks through setup.
    """
    import webbrowser

    from selecta.web import server as web_server
    from selecta.web.runner import JobRunner

    app_ctx = _ctx(ctx)
    web_app = web_server.WebApp(paths=app_ctx.paths, token=web_server.new_token())
    web_app.runner = JobRunner(app_ctx.paths, _make_dispatch(app_ctx))
    server = web_server.make_server(web_app, "127.0.0.1", port)
    url = f"http://127.0.0.1:{port}/?token={web_app.token}"
    console.print(f"[green]{APP_NAME} web[/green] -> {url}")
    console.print("[dim]Ctrl-C to stop.[/dim]")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        console.print("\nStopped.")
    finally:
        server.server_close()


@app.command(
    name="app",
    help=f"Open {APP_NAME} in your browser and keep fetching new music while it's open.",
)
def open_app(
    ctx: typer.Context,
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8765,
) -> None:
    """What the double-click launcher runs: setup on first launch, the dashboard after."""
    from selecta.web.launch import run_app

    app_ctx = _ctx(ctx)
    code = run_app(
        app_ctx.paths,
        port,
        _make_dispatch(app_ctx),
        say=lambda message: console.print(message, markup=False, highlight=False, soft_wrap=True),
    )
    if code:
        raise typer.Exit(code=code)


@app.command()
def status(ctx: typer.Context) -> None:
    """Show where things stand: counts, misses, and dropped tracks."""
    app_ctx = _ctx(ctx)
    with _open_db(app_ctx) as db:
        counts = db.status_counts()
        last = db.last_sync_run()
        missed = db.missed_tracks()
        stale = db.stale_memberships()

    table = Table(title=f"{APP_NAME} status")
    table.add_column("State")
    table.add_column("Tracks", justify="right")
    for state in TrackStatus:
        table.add_row(state.value, str(counts.get(state.value, 0)))
    console.print(table)

    if missed:
        console.print(
            f"\n[yellow]Not found on Soulseek yet[/yellow] ({len(missed)} — retried every run; "
            "loosen sync settings to widen the search):"
        )
        for track in missed:
            note = f"  [dim]{track.attempts}x, {track.note}[/dim]" if track.note else ""
            console.print(f"  • {escape(track.label)}{note}")
    if stale:
        console.print(
            f"\n[yellow]Dropped from a playlist, still in your library[/yellow] ({len(stale)} — "
            f"'{APP_NAME} prune' deletes those no playlist lists):"
        )
        for playlist_name, track in stale:
            was_in = f"[dim](was in: {escape(playlist_name)})[/dim]"
            console.print(f"  • {escape(track.label)}  {was_in}")
    if last is not None:
        console.print(
            f"Last download run: #{last.id} — {last.added} downloaded, {last.failed} missed "
            f"({last.finished_at or 'in progress'})."
        )
    else:
        console.print("No download runs yet.")


@app.command(
    name="spotify-auth",
    # Interpolated, so it lives here rather than in the docstring Typer would read.
    help=f"Authorize {APP_NAME} to read your Spotify playlists (one-time).",
)
def spotify_auth(ctx: typer.Context) -> None:
    """Authorize with Spotify and store the refresh token in .env."""
    from selecta.spotify_auth import SCOPES, AuthError, run_auth_flow
    from selecta.wizard import write_env

    app_ctx = _ctx(ctx)
    secrets = load_secrets(app_ctx.paths.env_file)
    console.print(
        "Opening your browser to authorize with Spotify…\n"
        "  (redirect: http://127.0.0.1:48721/callback — waiting up to 5 minutes)"
    )
    try:
        refresh_token, granted = run_auth_flow(secrets)
    except AuthError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from None
    write_env(app_ctx.paths.env_file, {"SPOTIFY_REFRESH_TOKEN": refresh_token})
    console.print(f"[green]Authorized.[/green] Refresh token saved to {app_ctx.paths.env_file}.")
    missing = [s for s in SCOPES if s not in granted.split()]
    if missing:
        console.print(
            f"[yellow]Warning:[/yellow] granted scopes are missing: {', '.join(missing)} — "
            "private playlists may not be readable."
        )


@app.command()
def prune(
    ctx: typer.Context,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Delete without asking for confirmation.")
    ] = False,
) -> None:
    """Delete files for tracks that every playlist has dropped.

    Only tracks with no playlist still listing them are touched, and never one
    you enqueued by hand. Nothing runs this for you — deleting is always an
    explicit decision.
    """
    app_ctx = _ctx(ctx)
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        candidates = db.prunable_tracks()
        if not candidates:
            console.print("Nothing to prune — every downloaded track is still in a playlist.")
            return
        console.print(
            f"[yellow]{len(candidates)} track(s)[/yellow] were dropped by every playlist "
            "that had them:"
        )
        for track in candidates:
            console.print(f"  • {escape(track.label)}  [dim]{track.filepath}[/dim]")
        if not yes and not typer.confirm("Delete these files?"):
            console.print("Aborted — nothing deleted.")
            raise typer.Exit(code=1)
        from selecta.db import EventKind

        deleted = 0
        for track in candidates:
            if track.filepath and Path(track.filepath).exists():
                Path(track.filepath).unlink()
                deleted += 1
            db.record_event(
                EventKind.TRACK_FORGOTTEN, track_id=track.id, title=track.title,
                artist=track.artists, detail=f"pruned {track.filepath}",
            )
            db.delete_track(track.id)
        console.print(
            f"[green]Pruned:[/green] {deleted} file(s) deleted (see '{APP_NAME} history')."
        )


@app.command()
def history(
    ctx: typer.Context,
    since: Annotated[
        str, typer.Option("--since", help="How far back: 7d, 24h, 2w, or a date (2026-08-01).")
    ] = "7d",
) -> None:
    """What changed in the library: arrivals, replacements, removals, playlists."""
    from selecta.db import EventKind
    from selecta.history import describe_track, group_events, parse_since

    app_ctx = _ctx(ctx)
    try:
        cutoff = parse_since(since)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from None

    with _open_db(app_ctx) as db:
        events = db.events_since(cutoff.isoformat(timespec="seconds"))
    day = cutoff.date().isoformat()
    console.rule(f"{APP_NAME} history — since {day} ({since})")
    if not events:
        console.print(f"Nothing happened since {day}. Run '{APP_NAME} run' to fetch new music.")
        return

    grouped = group_events(events)
    sections = (
        (EventKind.TRACK_ADDED, "[green]Added[/green]"),
        (EventKind.TRACK_REPLACED, "[cyan]Replaced by a better copy[/cyan]"),
        (EventKind.TRACK_REQUEUED, "[yellow]Went missing — downloading again[/yellow]"),
        (EventKind.TRACK_FORGOTTEN, "[yellow]Forgotten[/yellow]"),
    )
    for kind, heading in sections:
        items = grouped.get(kind.value, [])
        if items:
            console.print(f"\n{heading} ({len(items)})")
            for ev in items:
                detail = f"  [dim]{escape(ev.detail)}  {ev.at[:10]}[/dim]" if ev.detail else ""
                console.print(f"  • {escape(describe_track(ev))}{detail}")
    membership = [("+", ev) for ev in grouped.get(EventKind.MEMBERSHIP_ADDED.value, [])] + [
        ("−", ev) for ev in grouped.get(EventKind.MEMBERSHIP_REMOVED.value, [])
    ]
    if membership:
        console.print(f"\n[magenta]Playlist changes[/magenta] ({len(membership)})")
        for sign, ev in membership:
            console.print(f"  {sign} {escape(ev.detail or '?')}: {escape(describe_track(ev))}")


if __name__ == "__main__":
    app()
