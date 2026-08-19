# SPDX-License-Identifier: AGPL-3.0-or-later
"""The ``selecta`` command-line interface."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from selecta import APP_NAME, __version__, install_hint
from selecta.config import (
    AppPaths,
    ConfigError,
    Secrets,
    Settings,
    Watchlist,
    WatchlistEntry,
    add_watchlist_entry,
    load_secrets,
    load_settings,
    load_watchlist,
    resolve_paths,
)
from selecta.db import Database, SourceChannel, TrackStatus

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


def _configure_logging(verbose: bool, log_file: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file))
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

    from selecta.feeds import canonical_source, is_feed_source

    app_ctx = _ctx(ctx)
    if not is_feed_source(source):
        console.print(
            f"[red]Not a watchable source.[/red] The watchlist holds Spotify playlist URLs\n"
            f"and local .txt lists (one 'Artist - Title' per line) that are re-polled every\n"
            f"run. For a single track or an 'artist - title' search, use:\n"
            f"  [bold]{APP_NAME} enqueue \"{source}\"[/bold]"
        )
        raise typer.Exit(code=2)
    resolved = canonical_source(source)
    if resolved.endswith(".txt") and not Path(resolved).is_file():
        console.print(f"[red]Local list not found:[/red] {resolved}")
        raise typer.Exit(code=2)
    entry = WatchlistEntry(source=resolved, name=name)
    watchlist = add_watchlist_entry(app_ctx.paths.config_dir, entry)
    console.print(
        Panel.fit(
            f"[green]Added[/green] {resolved}\n"
            f"Watching {len(watchlist.entries)} source(s).\n\n"
            f"Next: [bold]{APP_NAME} run[/bold] to download, analyze, and tag.",
            title=f"{APP_NAME} add",
        )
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
# Pipeline steps — shared by the individual commands and `run`, which loads
# settings/secrets/watchlist and opens the DB exactly once.
# --------------------------------------------------------------------------- #


def _ensure_downloader(app_ctx: AppContext, settings: Settings) -> Path:
    from selecta.sync import SLDL_RELEASE, ensure_sldl

    return ensure_sldl(
        app_ctx.paths.bin_dir, release=settings.sync.sldl_release or SLDL_RELEASE
    )


def _do_sync(
    db: Database,
    app_ctx: AppContext,
    *,
    settings: Settings,
    secrets: Secrets,
    watchlist: Watchlist,
) -> None:
    from selecta.library import ingest_tracks
    from selecta.sync import run_sync

    if not watchlist.entries:
        console.print("Watchlist is empty. Add playlists with [bold]add[/bold].")
        return
    if not (secrets.slsk_user and secrets.slsk_pass):
        console.print(
            "[red]Soulseek credentials missing[/red] — set SLSK_USER and SLSK_PASS in "
            f"{app_ctx.paths.env_file} (downloads are skipped until then)."
        )
        return

    binary = _ensure_downloader(app_ctx, settings)
    summary = run_sync(
        db,
        settings=settings,
        entries=watchlist.entries,
        secrets=secrets,
        binary=binary,
        output_dir=app_ctx.paths.downloads_dir,
        work_dir=app_ctx.paths.data_dir,
    )
    # Ingest organizes downloads into the library (WAV→FLAC, name_format).
    ingested = ingest_tracks(db, settings)
    msg = f"[green]Synced:[/green] {summary.added} added, {summary.failed} failed"
    if summary.sources_failed:
        msg += f" ({summary.sources_failed} source(s) errored)"
    msg += f"; ingested {ingested.ingested} (deduped {ingested.deduped})."
    console.print(msg)


def _do_poll_and_drain(
    db: Database,
    app_ctx: AppContext,
    *,
    settings: Settings,
    secrets: Secrets,
    watchlist: Watchlist,
) -> None:
    """Poll watched playlists into the queue, then drain pending requests."""
    from selecta.feeds import resolve_feed
    from selecta.library import ingest_tracks
    from selecta.queue import drain_queue, poll_playlists

    if any(resolve_feed(e.source) is not None for e in watchlist.entries):
        poll = poll_playlists(db, watchlist.entries, secrets)
        skipped = f", {poll.skipped} feed(s) skipped" if poll.skipped else ""
        console.print(
            f"[green]Polled:[/green] {poll.queued} queued, "
            f"{poll.duplicates} already had{skipped}."
        )

    if db.queue_by_status("pending"):
        binary = _ensure_downloader(app_ctx, settings)
        drain = drain_queue(
            db,
            settings,
            secrets,
            binary=binary,
            output_dir=app_ctx.paths.downloads_dir,
            work_dir=app_ctx.paths.data_dir,
        )
        ingest_tracks(db, settings)
        console.print(f"[green]Drained queue:[/green] {drain.done} got, {drain.failed} missed.")


def _do_dedup(db: Database) -> None:
    from selecta.library import dedup as run_dedup
    from selecta.library import reconcile

    gone = reconcile(db)
    if gone.forgotten:
        console.print(
            f"[yellow]Forgot {len(gone.forgotten)} track(s)[/yellow] whose files were "
            "deleted from the library."
        )
    result = run_dedup(db)
    console.print(
        f"[green]Dedup:[/green] {len(result.kept)} kept, removed {len(result.removed)}."
    )


def _do_analyze(db: Database, app_ctx: AppContext, *, settings: Settings) -> None:
    from selecta.analyze import analyze_tracks, build_analyzer

    pending = db.tracks_needing_analysis(settings.analysis.analyzer_version)
    if not pending:
        console.print("Nothing to analyze.")
        return
    import importlib.util

    if importlib.util.find_spec("essentia") is None:
        console.print(
            f"[red]Essentia isn't installed[/red] — {len(pending)} track(s) are waiting.\n"
            f"Install it with: {install_hint('analysis')}  (they'll be analyzed next run)."
        )
        return
    analyzer = build_analyzer(settings, models_dir=app_ctx.paths.models_dir)
    summary = analyze_tracks(db, analyzer)
    console.print(f"[green]Analyzed:[/green] {summary.analyzed} ok, {summary.failed} failed.")


def _do_import_inbox(db: Database, *, settings: Settings) -> None:
    from selecta.importer import sweep_inbox

    summary = sweep_inbox(db, settings)
    if summary is not None and (summary.imported or summary.duplicates or summary.failed):
        console.print(
            f"[green]Inbox:[/green] imported {summary.imported}, "
            f"{summary.duplicates} duplicate(s), {summary.failed} failed."
        )


def _do_tag(db: Database, *, settings: Settings, refresh: bool = False) -> None:
    from selecta.tag import tag_tracks

    summary = tag_tracks(db, settings, refresh=refresh)
    console.print(f"[green]Tag:[/green] tagged {summary.tagged}, {summary.failed} failed.")


@app.command()
def sync(ctx: typer.Context) -> None:
    """Download missing tracks for each watched playlist via sockseek."""
    app_ctx = _ctx(ctx)
    settings = _settings(app_ctx)
    watchlist = load_watchlist(app_ctx.paths.config_dir)
    secrets = load_secrets(app_ctx.paths.env_file)
    with _open_db(app_ctx) as db:
        _do_sync(db, app_ctx, settings=settings, secrets=secrets, watchlist=watchlist)


@app.command()
def dedup(ctx: typer.Context) -> None:
    """Collapse duplicate tracks, keeping the preferred (lossless) copy."""
    app_ctx = _ctx(ctx)
    with _open_db(app_ctx) as db:
        _do_dedup(db)


@app.command()
def analyze(ctx: typer.Context) -> None:
    """Analyze downloaded tracks (BPM, key/Camelot, energy, genre, mood)."""
    app_ctx = _ctx(ctx)
    settings = _settings(app_ctx)
    with _open_db(app_ctx) as db:
        _do_analyze(db, app_ctx, settings=settings)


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
    settings = _settings(app_ctx)
    with _open_db(app_ctx) as db:
        _do_tag(db, settings=settings, refresh=refresh)


@app.command()
def status(ctx: typer.Context) -> None:
    """Show pipeline state: counts by status, last sync, backlog."""
    app_ctx = _ctx(ctx)
    with _open_db(app_ctx) as db:
        counts = db.status_counts()
        last = db.last_sync_run()
        queue_counts = db.queue_status_counts()

    table = Table(title=f"{APP_NAME} status")
    table.add_column("State")
    table.add_column("Tracks", justify="right")
    for state in TrackStatus:
        table.add_row(state.value, str(counts.get(state.value, 0)))
    console.print(table)

    queued = sum(queue_counts.values())
    if queued:
        active = queue_counts.get("pending", 0) + queue_counts.get("downloading", 0)
        console.print(f"Queue: {active} waiting, {queue_counts.get('done', 0)} done, "
                      f"{queue_counts.get('failed', 0)} failed.")

    with _open_db(app_ctx) as db:
        not_found = db.queue_by_status("failed")
        stale = db.stale_memberships()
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
    from selecta.wizard import _write_env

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
    _write_env(app_ctx.paths.env_file, {"SPOTIFY_REFRESH_TOKEN": refresh_token})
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

    with _open_db(app_ctx) as db:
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
            _do_dedup(db)
            _do_analyze(db, app_ctx, settings=settings)
            _do_tag(db, settings=settings)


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

    def _is_spotify_feed(source: str) -> bool:
        feed = resolve_feed(source)
        return feed is not None and feed.kind in (
            FeedKind.SPOTIFY_PLAYLIST, FeedKind.SPOTIFY_LIKED, FeedKind.SPOTIFY_TOP
        )

    with _open_db(app_ctx) as db:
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
    """Chain sync → poll → drain → dedup → analyze → tag (the scheduler's entrypoint)."""
    console.rule(f"{APP_NAME} run")
    app_ctx = _ctx(ctx)
    settings = _settings(app_ctx)
    watchlist = load_watchlist(app_ctx.paths.config_dir)
    secrets = load_secrets(app_ctx.paths.env_file)
    with _open_db(app_ctx) as db:
        _do_sync(db, app_ctx, settings=settings, secrets=secrets, watchlist=watchlist)
        _do_poll_and_drain(db, app_ctx, settings=settings, secrets=secrets, watchlist=watchlist)
        _do_import_inbox(db, settings=settings)
        _do_dedup(db)
        _do_analyze(db, app_ctx, settings=settings)
        _do_tag(db, settings=settings)


if __name__ == "__main__":
    app()
