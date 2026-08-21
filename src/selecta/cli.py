# SPDX-License-Identifier: AGPL-3.0-or-later
"""The ``selecta`` command-line interface."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import cache
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from selecta import APP_NAME, __version__, install_hint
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
from selecta.db import Database, QueueStatus, SourceChannel, TrackStatus
from selecta.importer import ImportSummary
from selecta.locking import AlreadyRunning, pipeline_lock
from selecta.pipeline import (
    AnalyzeStep,
    DedupStep,
    PipelineContext,
    PollDrainStep,
    SkipReason,
    SyncStep,
    analyze_step,
    dedup_step,
    inbox_step,
    poll_and_drain_step,
    scan_step,
    sync_step,
    tag_step,
)
from selecta.tag import TagSummary

app = typer.Typer(
    name=APP_NAME,
    help=(
        f"{APP_NAME} — automate a DJ music pipeline: Spotify playlists → Soulseek "
        "download → dedup → analyze (BPM/key/energy/genre/mood) → tag for rekordbox.\n\n"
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


def _configure_logging(verbose: bool, log_file: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                log_file, maxBytes=_LOG_MAX_BYTES, backupCount=_LOG_BACKUPS, encoding="utf-8"
            )
        )
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=f"%(asctime)s {APP_NAME} %(levelname)s %(message)s",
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
        Path | None, typer.Option("--data", help="Data directory (db, bin, models, logs).")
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


def _open_db(app_ctx: AppContext) -> Database:
    return Database.open(app_ctx.paths.db_path)


@contextmanager
def _exclusive(app_ctx: AppContext) -> Iterator[None]:
    """Refuse to start when another run — CLI or browser — already holds the lock."""
    try:
        with pipeline_lock(app_ctx.paths):
            yield
    except AlreadyRunning as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from None


# --- Commands -----------------------------------------------------------


@app.command()
def version() -> None:
    """Print the installed version."""
    typer.echo(f"{APP_NAME} {__version__}")


@app.command()
def guide() -> None:
    """A hands-on walkthrough: setup, adding music, running, rekordbox import."""
    from rich.markdown import Markdown

    console.print(
        Markdown(
            f"""
# {APP_NAME} — how it works

**Pipeline:** watch Spotify playlists → download from Soulseek (sockseek) →
dedup → analyze (BPM, key/Camelot, energy, genre, mood) → write tags →
import into rekordbox (manual, by design).

## 1. First-time setup

- `{APP_NAME} init` — interactive: library path, formats, credentials.
  Also fetches the sockseek downloader.
- `{APP_NAME} doctor` — checks every dependency and tells you how to fix
  what's missing.
- Or Docker: `./setup.sh` in the repo does all of it in a container.

## 2. Add music

- `{APP_NAME} add <spotify playlist url>` — watch a playlist. Every `run`
  re-polls it and fetches what's new.
- `{APP_NAME} add spotify:liked` / `spotify:top` — watch your Liked Songs or
  Top Tracks the same way (needs `{APP_NAME} spotify-auth` once).
- `{APP_NAME} add mylist.txt` — watch a local list: one `Artist - Title`
  per line, `#` comments; edits are picked up every run.
- `{APP_NAME} enqueue "Artist - Title"` (or a Spotify track link) — queue a
  single track for the next run.
- `{APP_NAME} import <files/folders> --playlist Name` — move music you
  already own into the library (deduped, analyzed, tagged). Or set
  `library.inbox_path` in settings.yaml and drop files there — every `run`
  sweeps it.

## 3. Run

- `{APP_NAME} run` — does everything: sync watched playlists, drain the
  queue, dedup (keeps the best copy), analyze, tag.
- `{APP_NAME} status` — where things stand; safe to re-run everything, work
  already done is skipped.
- `{APP_NAME} history --since 7d` — what changed: new tracks, removals,
  playlist changes.
- `{APP_NAME} prune` — optional cleanup: deletes local files for tracks you
  removed from your Spotify playlists (asks first; never touches imports).
- Files land in your configured library path, named
  `{{artist}} - {{title}}` by default (see `settings.yaml`).

## 4. Into rekordbox

Analysis is written into the files' tags (key in KEY/initialkey, BPM,
energy + mood in comments/grouping). In rekordbox: import the library
folder, and turn OFF rekordbox's own key analysis so your tags win.
See `docs/analysis.md`.

## When something breaks

- `{APP_NAME} doctor` first; `docs/troubleshooting.md` second.
- Need a sockseek option we don't expose? Add it to `sync.extra_args` in
  `settings.yaml` (e.g. `--fast-search`, `--desperate`) — it is passed
  through to every download.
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
            f"  1. [bold]{APP_NAME} doctor[/bold]            check your environment\n"
            f"  2. [bold]{APP_NAME} add <url|query>[/bold]   add a playlist or track\n"
            f"  3. [bold]{APP_NAME} run[/bold]               download → analyze → tag\n\n"
            f"[dim]Tip: tweak settings.yaml for format/key options; pass extra sldl\n"
            f"flags via sync.extra_args there. See docs/ for the full reference.[/dim]",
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

    secrets_env = _secrets_env(app_ctx)
    results = run_checks(app_ctx.paths, settings, env=secrets_env)

    from rich.markup import escape

    table = Table(title=f"{APP_NAME} doctor")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Fix")
    for r in results:
        mark = "[green]ok[/green]" if r.ok else "[red]MISSING[/red]"
        req = "" if r.required else " (optional)"
        # Fix strings can contain brackets (e.g. a pip extra); escape them
        # so Rich doesn't treat them as markup tags.
        table.add_row(f"{escape(r.name)}{req}", mark, "" if r.ok else escape(r.fix))
    console.print(table)

    if settings is None:
        console.print(
            f"[yellow]No config yet.[/yellow] Run [bold]{APP_NAME} init[/bold] to create one "
            "(the library-writable check is skipped until then)."
        )
    if not all_required_ok(results):
        console.print(
            "[red]Some required dependencies are missing.[/red] "
            "Install the ones marked MISSING above, then re-run doctor."
        )
        raise typer.Exit(code=1)
    console.print(
        f"[green]All required checks passed — you're ready.[/green] "
        f"Try [bold]{APP_NAME} run[/bold]."
    )


def _remind_missing(app_ctx: AppContext, settings: Settings | None) -> None:
    """Post-init nudge: list anything doctor would flag, with the exact fix."""
    from selecta.doctor import run_checks

    results = run_checks(app_ctx.paths, settings, env=_secrets_env(app_ctx))
    missing = [r for r in results if not r.ok]
    if not missing:
        console.print("[green]Environment check: everything's in place.[/green]")
        return
    console.print(
        "\n[yellow]Still missing[/yellow] (the pipeline degrades or skips without these):"
    )
    for r in missing:
        req = "[red]required[/red]" if r.required else "[dim]optional[/dim]"
        console.print(f"  • {r.name} ({req}) — {r.detail}\n    fix: {r.fix}")
    console.print(f"[dim]Re-check anytime with '{APP_NAME} doctor'.[/dim]")


def _provision_downloader(app_ctx: AppContext, settings: Settings | None) -> None:
    """Fetch the pinned sockseek binary if it's missing; degrade to a warning."""
    from selecta.sync import SLDL_RELEASE, SldlError, installed_binary_path

    release = (settings.sync.sldl_release if settings else None) or SLDL_RELEASE
    try:
        if installed_binary_path(app_ctx.paths.bin_dir, release).exists():
            return
        with console.status("Fetching the sockseek downloader…"):
            from selecta.sync import ensure_sldl

            ensure_sldl(app_ctx.paths.bin_dir, release=release)
        console.print("[green]Fetched[/green] the sockseek downloader.")
    except SldlError as exc:
        console.print(
            f"[yellow]Couldn't fetch sockseek now[/yellow] ({exc}); "
            "it will be retried on the first sync."
        )


def _secrets_env(app_ctx: AppContext) -> dict[str, str]:
    """Expose loaded secrets to doctor's env-based checks without leaking them."""
    secrets = load_secrets(app_ctx.paths.env_file)
    out: dict[str, str] = {}
    if secrets.slsk_user:
        out["SLSK_USER"] = secrets.slsk_user
    if secrets.slsk_pass:
        out["SLSK_PASS"] = secrets.slsk_pass
    return out


@app.command()
def add(
    ctx: typer.Context,
    source: Annotated[
        str, typer.Argument(help="Spotify playlist URL or a local .txt list to watch.")
    ],
    name: Annotated[
        str | None, typer.Option(help="Friendly name (shows up in Comment tags).")
    ] = None,
) -> None:
    """Watch a source: it is re-polled and downloaded on every run."""
    from rich.panel import Panel

    from selecta.sources import SourceError, add_source

    app_ctx = _ctx(ctx)
    try:
        added = add_source(app_ctx.paths.config_dir, source, name=name)
    except SourceError as exc:
        # The domain layer says what is wrong; naming the command that *would*
        # work is front-end-specific, so the hint is added here.
        console.print(f"[red]{exc}[/red]")
        console.print(f'  Try: [bold]{APP_NAME} enqueue "{source}"[/bold]')
        raise typer.Exit(code=2) from None
    console.print(
        Panel.fit(
            f"[green]Added[/green] {added.source}\n"
            f"Watching {added.total} source(s).\n\n"
            f"Next: [bold]{APP_NAME} run[/bold] to download, analyze, and tag.",
            title=f"{APP_NAME} add",
        )
    )


@app.command()
def unwatch(
    ctx: typer.Context,
    source: Annotated[
        str, typer.Argument(help="Watched source URL/path, or the playlist's name.")
    ],
) -> None:
    """Stop watching a source and mark its tracks as removed-from-playlist.

    The polling loop deliberately skips feeds that fail to read (a deleted
    Spotify playlist 404s exactly like an outage), so removing a playlist you
    deleted upstream is an explicit act: unwatch it, then run ``prune`` if you
    also want the local files gone.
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
        f"They stay on disk — run [bold]{APP_NAME} prune[/bold] to delete the ones "
        "no other playlist still uses."
    )


@app.command()
def enqueue(
    ctx: typer.Context,
    source: Annotated[str, typer.Argument(help="Spotify URL or 'artist - title' query.")],
) -> None:
    """Queue one track; it downloads on the next run."""
    from selecta.queue import enqueue as enqueue_request

    app_ctx = _ctx(ctx)
    with _open_db(app_ctx) as db:
        result = enqueue_request(db, source)
    if result.outcome == "duplicate":
        console.print(f"[yellow]Already have it[/yellow] — skipped the search for {source!r}.")
    else:
        console.print(f"[green]Queued[/green] {source!r}. It'll download on the next run.")


# --------------------------------------------------------------------------- #
# Renderers — the pipeline itself lives in selecta.pipeline; everything here
# only turns a step's result into console output.
# --------------------------------------------------------------------------- #


def _context(app_ctx: AppContext, settings: Settings) -> PipelineContext:
    return PipelineContext(
        paths=app_ctx.paths,
        settings=settings,
        secrets=load_secrets(app_ctx.paths.env_file),
        watchlist=load_watchlist(app_ctx.paths.config_dir),
    )


def _render_sync(result: SyncStep, ctx: PipelineContext) -> None:
    if result.skipped is SkipReason.EMPTY_WATCHLIST:
        console.print("Watchlist is empty. Add playlists with [bold]add[/bold].")
        return
    if result.skipped is SkipReason.NO_CREDENTIALS:
        console.print(
            "[red]Soulseek credentials missing[/red] — set SLSK_USER and SLSK_PASS in "
            f"{ctx.paths.env_file} (downloads are skipped until then)."
        )
        return
    assert result.sync is not None and result.ingest is not None
    message = (
        f"[green]Synced:[/green] {result.sync.added} added, {result.sync.failed} failed"
    )
    if result.sync.sources_failed:
        message += f" ({result.sync.sources_failed} source(s) errored)"
    message += (
        f"; ingested {result.ingest.ingested} (deduped {result.ingest.deduped})."
    )
    console.print(message)


def _render_poll_drain(result: PollDrainStep) -> None:
    if result.poll is not None:
        skipped = f", {result.poll.skipped} feed(s) skipped" if result.poll.skipped else ""
        console.print(
            f"[green]Polled:[/green] {result.poll.queued} queued, "
            f"{result.poll.duplicates} already had{skipped}."
        )
    if result.drain is not None:
        console.print(
            f"[green]Drained queue:[/green] {result.drain.done} got, "
            f"{result.drain.failed} missed."
        )


def _render_inbox(summary: ImportSummary | None) -> None:
    if summary is not None and (summary.imported or summary.duplicates or summary.failed):
        console.print(
            f"[green]Inbox:[/green] imported {summary.imported}, "
            f"{summary.duplicates} duplicate(s), {summary.failed} failed."
        )


def _render_scan(summary: ImportSummary | None) -> None:
    if summary is not None and (summary.imported or summary.failed):
        console.print(
            f"[green]Scan:[/green] adopted {summary.imported} untracked file(s), "
            f"{summary.failed} failed."
        )


def _render_dedup(result: DedupStep) -> None:
    if result.forgotten:
        console.print(
            f"[yellow]Forgot {len(result.forgotten)} track(s)[/yellow] whose files were "
            "deleted from the library."
        )
    console.print(
        f"[green]Dedup:[/green] {len(result.kept)} kept, removed {len(result.removed)}."
    )


def _render_analyze(result: AnalyzeStep) -> None:
    if result.skipped is SkipReason.NOTHING_TO_DO:
        console.print("Nothing to analyze.")
        return
    if result.skipped is SkipReason.ESSENTIA_MISSING:
        console.print(
            f"[red]Essentia isn't installed[/red] — {result.pending} track(s) are waiting.\n"
            f"Install it with: {install_hint('analysis')}  (they'll be analyzed next run)."
        )
        return
    assert result.summary is not None
    console.print(
        f"[green]Analyzed:[/green] {result.summary.analyzed} ok, "
        f"{result.summary.failed} failed."
    )


def _render_tag(summary: TagSummary) -> None:
    console.print(f"[green]Tag:[/green] tagged {summary.tagged}, {summary.failed} failed.")


def _select_entries(
    entries: list[WatchlistEntry], source: str | None
) -> list[WatchlistEntry]:
    """The watchlist entries matching ``source``; all of them when it is None.

    Matches the canonical source or the friendly name, case-insensitively —
    the same two handles ``unwatch`` accepts, so one spelling works everywhere.
    """
    if source is None:
        return entries
    from selecta.feeds import canonical_source

    wanted = canonical_source(source)
    needle = source.strip().lower()
    chosen = [
        e
        for e in entries
        if e.source == wanted or (e.name or "").strip().lower() == needle
    ]
    if not chosen:
        console.print(f"[red]Not a watched source:[/red] {source!r}. Watching:")
        for e in entries:
            console.print(f"  • {e.source}" + (f"  ({e.name})" if e.name else ""))
        raise typer.Exit(code=2)
    return chosen


@app.command()
def sync(
    ctx: typer.Context,
    source: Annotated[
        str | None,
        typer.Option(
            "--source", "-s",
            help="Sync only this watched source (URL/path or its friendly name).",
        ),
    ] = None,
) -> None:
    """Download missing tracks for each watched playlist via sockseek.

    ``--source`` narrows the run to one entry, so a playlist you just added
    can be fetched without re-walking every other source first.
    """
    app_ctx = _ctx(ctx)
    pipeline_ctx = _context(app_ctx, _settings(app_ctx))
    if source is not None:
        # Watchlist is a pydantic model; PipelineContext is a dataclass.
        chosen = _select_entries(pipeline_ctx.watchlist.entries, source)
        pipeline_ctx = replace(
            pipeline_ctx,
            watchlist=pipeline_ctx.watchlist.model_copy(update={"entries": chosen}),
        )
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        _render_sync(sync_step(db, pipeline_ctx), pipeline_ctx)


@app.command()
def ingest(ctx: typer.Context) -> None:
    """Organize already-downloaded tracks into the library, without syncing.

    The download phase registers files where the downloader wrote them — one
    folder per playlist. Laying them out (WAV/AIFF to FLAC, renamed per
    name_format, empty folders removed) is normally the tail of `sync`, so a
    run stopped mid-download leaves them stranded. This is that tail on its
    own: no network, no Spotify, resumable and idempotent.
    """
    from selecta.importer import prune_empty_dirs
    from selecta.library import ingest_tracks

    app_ctx = _ctx(ctx)
    settings = _settings(app_ctx)
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        summary = ingest_tracks(db, settings)
    prune_empty_dirs(settings.library.path)
    console.print(
        f"Ingested {summary.ingested} track(s), {summary.deduped} already present, "
        f"{summary.failed} failed."
    )
    for track_id, message in summary.failures:
        console.print(f"  [red]•[/red] track {track_id}: {message}")


@app.command()
def dedup(ctx: typer.Context) -> None:
    """Collapse duplicate tracks, keeping the preferred (lossless) copy."""
    app_ctx = _ctx(ctx)
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        _render_dedup(dedup_step(db))


@app.command()
def analyze(ctx: typer.Context) -> None:
    """Analyze downloaded tracks (BPM, key/Camelot, energy, genre, mood)."""
    app_ctx = _ctx(ctx)
    pipeline_ctx = _context(app_ctx, _settings(app_ctx))
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        _render_analyze(analyze_step(db, pipeline_ctx))


@app.command()
def tag(
    ctx: typer.Context,
    refresh: Annotated[
        bool,
        typer.Option("--refresh", "-r", help="Also re-write already-tagged tracks "
                     "(after vocab/layout changes; no re-analysis)."),
    ] = False,
) -> None:
    """Write analysis into file tags (rekordbox-readable fields)."""
    app_ctx = _ctx(ctx)
    pipeline_ctx = _context(app_ctx, _settings(app_ctx))
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        _render_tag(tag_step(db, pipeline_ctx, refresh=refresh))


@app.command()
def serve(
    ctx: typer.Context,
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8765,
    open_browser: Annotated[
        bool, typer.Option("--open/--no-open", help="Open a browser window.")
    ] = False,
) -> None:
    """Serve the browser UI on 127.0.0.1.

    Reads the same settings and database as the CLI, and shares the pipeline
    lock, so the two are interchangeable rather than parallel.

    Binds loopback only, and endpoints that change state require the token in
    the printed URL — otherwise any page open in another tab could drive your
    pipeline without you seeing it.
    """
    import webbrowser

    from selecta.web.runner import JobRunner
    from selecta.web.server import WebApp, make_server, new_token

    app_ctx = _ctx(ctx)
    settings = _settings(app_ctx)

    def _dispatch(step: str) -> None:
        """Run one step, or the whole chain. Mirrors `run` exactly."""
        pipeline_ctx = _context(app_ctx, settings)
        with _open_db(app_ctx) as db:
            if step in {"run", "sync"}:
                sync_step(db, pipeline_ctx)
            if step == "run":
                poll_and_drain_step(db, pipeline_ctx)
                inbox_step(db, pipeline_ctx)
            if step in {"run", "scan"}:
                scan_step(db, pipeline_ctx)
            if step in {"run", "dedup"}:
                dedup_step(db)
            if step in {"run", "analyze"}:
                analyze_step(db, pipeline_ctx)
            if step in {"run", "tag"}:
                tag_step(db, pipeline_ctx)

    web_app = WebApp(paths=app_ctx.paths, token=new_token())
    web_app.runner = JobRunner(app_ctx.paths, _dispatch)
    server = make_server(web_app, "127.0.0.1", port)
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


@app.command()
def status(ctx: typer.Context) -> None:
    """Show pipeline state: counts by status, last sync, backlog."""
    app_ctx = _ctx(ctx)
    with _open_db(app_ctx) as db:
        counts = db.status_counts()
        last = db.last_sync_run()
        queue_counts = db.queue_status_counts()
        not_found = db.queue_by_status(QueueStatus.FAILED)
        stale = db.stale_memberships()

    table = Table(title=f"{APP_NAME} status")
    table.add_column("State")
    table.add_column("Tracks", justify="right")
    for state in TrackStatus:
        table.add_row(state.value, str(counts.get(state.value, 0)))
    console.print(table)

    queued = sum(queue_counts.values())
    if queued:
        active = (
            queue_counts.get(QueueStatus.PENDING.value, 0)
            + queue_counts.get(QueueStatus.DOWNLOADING.value, 0)
        )
        console.print(
            f"Queue: {active} waiting, "
            f"{queue_counts.get(QueueStatus.DONE.value, 0)} done, "
            f"{queue_counts.get(QueueStatus.FAILED.value, 0)} failed."
        )

    if not_found:
        console.print(
            f"\n[yellow]Not downloaded[/yellow] ({len(not_found)} — retried every run; "
            "loosen sync settings or delete with the queue):"
        )
        for item in not_found:
            console.print(f"  • {item.raw_input}" + (f"  [{item.note}]" if item.note else ""))
    if stale:
        console.print(
            f"\n[yellow]Removed from playlist, still in your library[/yellow] ({len(stale)} — "
            f"delete the file if you want it gone; {APP_NAME} never deletes for you):"
        )
        for playlist_name, track in stale:
            who = f"{track.artist} - {track.title}" if track.artist else (track.title or "?")
            console.print(f"  • {who}  [dim](was in: {playlist_name})[/dim]")
    if last is not None:
        console.print(
            f"Last sync: run #{last.id} — {last.added} added, {last.failed} failed "
            f"({last.finished_at or 'in progress'})."
        )
    else:
        console.print("No sync runs yet.")


@app.command(
    name="spotify-auth",
    # Interpolated, so it lives here rather than in the docstring Typer would read.
    help=f"Authorize {APP_NAME} with Spotify (playlists, Liked Songs, Top Tracks).",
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
    console.print(f"[green]Authorized.[/green] Refresh token saved to "
                  f"{app_ctx.paths.env_file}.")
    missing = [s for s in SCOPES if s not in granted.split()]
    if missing:
        console.print(f"[yellow]Warning:[/yellow] granted scopes are missing: "
                      f"{', '.join(missing)} — some feeds may 403.")
    else:
        console.print(
            f"Liked Songs and Top Tracks are ready: [bold]{APP_NAME} add spotify:liked[/bold]"
        )


@app.command(name="import")
def import_cmd(
    ctx: typer.Context,
    paths: Annotated[
        list[Path], typer.Argument(help="Audio files or folders to move into the library.")
    ],
    playlist: Annotated[
        str | None,
        typer.Option(
            "--playlist", "-p",
            help="Attach imports to this named collection (shows up in Comment tags).",
        ),
    ] = None,
) -> None:
    """Move your own audio files into the library: dedup, analyze, tag."""
    from selecta.importer import import_paths

    app_ctx = _ctx(ctx)
    settings = _settings(app_ctx)
    missing = [p for p in paths if not p.exists()]
    if missing:
        console.print(f"[red]Not found:[/red] {', '.join(str(p) for p in missing)}")
        raise typer.Exit(code=2)

    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        summary = import_paths(db, settings, paths, playlist_name=playlist)
        console.print(
            f"Imported {summary.imported} track(s), {summary.duplicates} already in the "
            f"library, {summary.failed} failed."
        )
        for name, message in summary.failures:
            console.print(f"  [red]•[/red] {name}: {message}")
        if playlist:
            console.print(f"Attached to playlist '{playlist}'.")
        if summary.imported:
            pipeline_ctx = _context(app_ctx, settings)
            _render_dedup(dedup_step(db))
            _render_analyze(analyze_step(db, pipeline_ctx))
            _render_tag(tag_step(db, pipeline_ctx))


@app.command()
def scan(ctx: typer.Context) -> None:
    """Adopt audio already in the library that selecta doesn't know about yet.

    Registers anything unregistered under `library.path`, re-lays every file
    out under the current `name_format` (flattening stale subfolders), then
    dedups, analyzes, and tags. Safe to re-run; `run` does this too.
    """
    app_ctx = _ctx(ctx)
    settings = _settings(app_ctx)
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        summary = scan_step(db, _context(app_ctx, settings))
        if summary is None:
            console.print(f"[yellow]Library not found:[/yellow] {settings.library.path}")
            raise typer.Exit(code=1)
        console.print(
            f"Adopted {summary.imported} untracked file(s); "
            f"{summary.duplicates} already known, {summary.failed} failed."
        )
        for name, message in summary.failures:
            console.print(f"  [red]•[/red] {name}: {message}")
        if summary.imported:
            pipeline_ctx = _context(app_ctx, settings)
            _render_dedup(dedup_step(db))
            _render_analyze(analyze_step(db, pipeline_ctx))
            _render_tag(tag_step(db, pipeline_ctx))


@app.command()
def prune(
    ctx: typer.Context,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Delete without asking for confirmation.")
    ] = False,
) -> None:
    """Delete local files for tracks removed from their Spotify feeds.

    Only tracks with NO remaining active playlist membership are touched, and
    only when a removal came from a Spotify feed (playlist / liked / top).
    Manual imports are never pruned. Optional by design: nothing runs this
    for you — deleting synced-away files is always an explicit decision.
    """
    from selecta.feeds import FeedKind, resolve_feed
    from selecta.library import reconcile

    app_ctx = _ctx(ctx)

    spotify_kinds = frozenset(
        {FeedKind.SPOTIFY_PLAYLIST, FeedKind.SPOTIFY_LIKED, FeedKind.SPOTIFY_TOP}
    )

    @cache  # the same handful of sources recurs across every candidate track
    def _is_spotify_feed(source: str) -> bool:
        feed = resolve_feed(source)
        return feed is not None and feed.kind in spotify_kinds

    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        candidates = [
            track
            for track, sources in db.removed_only_tracks()
            if track.channel != SourceChannel.IMPORT.value
            and any(_is_spotify_feed(s) for s in sources)
        ]
        if not candidates:
            console.print("Nothing to prune — no fully-removed Spotify-synced tracks.")
            return
        console.print(f"[yellow]{len(candidates)} track(s)[/yellow] were removed from their "
                      "Spotify feeds and belong to no other playlist:")
        for track in candidates:
            who = f"{track.artist} - {track.title}" if track.artist else (track.title or "?")
            console.print(f"  • {who}  [dim]{track.filepath}[/dim]")
        if not yes and not typer.confirm("Delete these files?"):
            console.print("Aborted — nothing deleted.")
            raise typer.Exit(code=1)
        deleted = 0
        for track in candidates:
            path = Path(track.filepath)
            if path.exists():
                path.unlink()
                deleted += 1
        gone = reconcile(db)
        console.print(f"[green]Pruned:[/green] {deleted} file(s) deleted, "
                      f"{len(gone.forgotten)} track(s) forgotten "
                      f"(see '{APP_NAME} history').")


@app.command()
def history(
    ctx: typer.Context,
    since: Annotated[
        str, typer.Option("--since", help="How far back: 7d, 24h, 2w, or a date (2026-08-01).")
    ] = "7d",
) -> None:
    """What changed in the library: adds, removals, replacements, playlists."""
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
    added = grouped.get(EventKind.TRACK_ADDED.value, [])
    if added:
        console.print(f"\n[green]Added[/green] ({len(added)})")
        for ev in added:
            channel = (ev.detail or "").removeprefix("channel=")
            console.print(f"  • {describe_track(ev)}  [dim]{channel}  {ev.at[:10]}[/dim]")
    replaced = grouped.get(EventKind.TRACK_REPLACED.value, [])
    if replaced:
        console.print(f"\n[cyan]Replaced by a better copy[/cyan] ({len(replaced)})")
        for ev in replaced:
            console.print(f"  • {describe_track(ev)}  [dim]{ev.detail or ''}[/dim]")
    forgotten = grouped.get(EventKind.TRACK_FORGOTTEN.value, [])
    if forgotten:
        console.print(f"\n[yellow]Forgotten — file deleted[/yellow] ({len(forgotten)})")
        for ev in forgotten:
            console.print(f"  • {describe_track(ev)}")
    membership = [
        ("+", ev) for ev in grouped.get(EventKind.MEMBERSHIP_ADDED.value, [])
    ] + [("−", ev) for ev in grouped.get(EventKind.MEMBERSHIP_REMOVED.value, [])]
    if membership:
        console.print(f"\n[magenta]Playlist changes[/magenta] ({len(membership)})")
        for sign, ev in membership:
            console.print(f"  {sign} {ev.detail or '?'}: {describe_track(ev)}")


@app.command(name="run")
def run_all(ctx: typer.Context) -> None:
    """Chain sync → poll → drain → inbox → scan → dedup → analyze → tag."""
    console.rule(f"{APP_NAME} run")
    app_ctx = _ctx(ctx)
    pipeline_ctx = _context(app_ctx, _settings(app_ctx))
    # Rendered step by step rather than at the end: a full run can take an hour,
    # and the operator should see each stage land as it happens.
    with _exclusive(app_ctx), _open_db(app_ctx) as db:
        _render_sync(sync_step(db, pipeline_ctx), pipeline_ctx)
        _render_poll_drain(poll_and_drain_step(db, pipeline_ctx))
        _render_inbox(inbox_step(db, pipeline_ctx))
        _render_scan(scan_step(db, pipeline_ctx))
        _render_dedup(dedup_step(db))
        _render_analyze(analyze_step(db, pipeline_ctx))
        _render_tag(tag_step(db, pipeline_ctx))


if __name__ == "__main__":
    app()
