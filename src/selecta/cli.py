# SPDX-License-Identifier: AGPL-3.0-or-later
"""The ``selecta`` command-line interface (PRD §8).

Thin Typer wiring over the module layer. Global flags (``--config``,
``--data``, ``--dry-run``, ``--verbose``, ``--log-file``) are handled once in
the callback and shared via the Typer context; each subcommand loads only what
it needs from :class:`~selecta.config.AppPaths`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from selecta import APP_NAME, __version__
from selecta.config import (
    AppPaths,
    ConfigError,
    Settings,
    WatchlistEntry,
    add_watchlist_entry,
    load_secrets,
    load_settings,
    load_watchlist,
    resolve_paths,
)
from selecta.db import Database, TrackStatus

app = typer.Typer(
    name=APP_NAME,
    help=(
        f"{APP_NAME} — automate a DJ music pipeline: Spotify/queries → Soulseek "
        "download → dedup → analyze (BPM/key/energy/genre/mood) → tag for rekordbox.\n\n"
        f"First time? Run '{APP_NAME} init', then '{APP_NAME} doctor', then '{APP_NAME} run'."
    ),
    no_args_is_help=True,
    add_completion=False,
)
console = Console()
_log = logging.getLogger(APP_NAME)


@dataclass
class AppContext:
    paths: AppPaths
    dry_run: bool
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
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Plan only; make no changes.")
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
    log_file: Annotated[
        Path | None, typer.Option("--log-file", help="Also write logs to this file.")
    ] = None,
) -> None:
    """Root callback: resolve paths and configure logging once."""
    _configure_logging(verbose, log_file)
    ctx.obj = AppContext(paths=resolve_paths(config, data), dry_run=dry_run, verbose=verbose)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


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


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


@app.command()
def version() -> None:
    """Print the installed version."""
    typer.echo(f"{APP_NAME} {__version__}")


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
        # Fix strings can contain brackets (e.g. selecta[analysis]); escape them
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
    source: Annotated[str, typer.Argument(help="Spotify playlist URL or 'artist - title' query.")],
    crate: Annotated[str | None, typer.Option(help="rekordbox crate/grouping name.")] = None,
    name: Annotated[str | None, typer.Option(help="Friendly name for the source.")] = None,
) -> None:
    """Append a playlist URL or loose query to the watchlist."""
    app_ctx = _ctx(ctx)
    entry = WatchlistEntry(source=source, name=name, crate=crate)
    if app_ctx.dry_run:
        console.print(f"[cyan]Would add[/cyan] {source} to the watchlist (dry-run).")
        return
    watchlist = add_watchlist_entry(app_ctx.paths.config_dir, entry)
    console.print(f"[green]Added[/green] {source} ({len(watchlist.entries)} sources watched).")


@app.command()
def enqueue(
    ctx: typer.Context,
    source: Annotated[str, typer.Argument(help="Spotify URL, 'artist - title', or a query.")],
    from_channel: Annotated[
        str, typer.Option("--from", help="Channel: cli | telegram.")
    ] = "cli",
) -> None:
    """Add a single track request to the ingestion queue (v0.2)."""
    from selecta.agent import build_resolver, resolve_and_enqueue

    app_ctx = _ctx(ctx)
    if app_ctx.dry_run:
        console.print(f"[cyan]Would queue[/cyan] {source!r} for the next run (dry-run).")
        return
    settings = _settings(app_ctx)
    secrets = load_secrets(app_ctx.paths.env_file)
    resolver = build_resolver(settings, api_key=secrets.llm_api_key)
    with _open_db(app_ctx) as db:
        result, resolved = resolve_and_enqueue(db, source, resolver=resolver, channel=from_channel)
    if result.outcome == "duplicate":
        console.print(f"[yellow]Already have it[/yellow] — skipped the search for {source!r}.")
    elif resolved is not None and resolved.title:
        who = f"{resolved.artist} - {resolved.title}" if resolved.artist else resolved.title
        console.print(f"[green]Queued[/green] (read as: {who}). Downloads on the next run.")
    else:
        console.print(f"[green]Queued[/green] {source!r}. It'll download on the next run.")


@app.command()
def sync(ctx: typer.Context) -> None:
    """Download missing tracks for each watchlist source via sldl."""
    from selecta.sync import SLDL_RELEASE, ensure_sldl, render_invocation, run_sync

    app_ctx = _ctx(ctx)
    settings = _settings(app_ctx)
    watchlist = load_watchlist(app_ctx.paths.config_dir)
    secrets = load_secrets(app_ctx.paths.env_file)
    if not watchlist.entries:
        console.print("Watchlist is empty. Add sources with [bold]add[/bold].")
        return

    download_dir = settings.library.path
    if app_ctx.dry_run:
        for entry in watchlist.entries:
            inv = render_invocation(
                binary=app_ctx.paths.bin_dir / "sldl",
                entry=entry,
                settings=settings,
                secrets=secrets,
                output_dir=download_dir,
                index_path=app_ctx.paths.data_dir / "_index.csv",
            )
            console.print(f"[dim]would run:[/dim] {' '.join(inv.argv)}")
        return

    from selecta.library import ingest_tracks

    binary = ensure_sldl(
        app_ctx.paths.bin_dir, release=settings.sync.sldl_release or SLDL_RELEASE
    )
    with _open_db(app_ctx) as db:
        summary = run_sync(
            db,
            settings=settings,
            entries=watchlist.entries,
            secrets=secrets,
            binary=binary,
            output_dir=download_dir,
            work_dir=app_ctx.paths.data_dir,
        )
        # Ingest organizes downloads into the library (WAV→FLAC, name_format).
        ingested = ingest_tracks(db, settings)
    console.print(
        f"[green]Synced:[/green] {summary.added} added, {summary.failed} failed; "
        f"ingested {ingested.ingested} (deduped {ingested.deduped})."
    )


@app.command()
def dedup(ctx: typer.Context) -> None:
    """Collapse duplicate tracks, keeping the preferred (lossless) copy."""
    from selecta.library import dedup as run_dedup

    app_ctx = _ctx(ctx)
    with _open_db(app_ctx) as db:
        result = run_dedup(db, dry_run=app_ctx.dry_run)
    verb = "would remove" if app_ctx.dry_run else "removed"
    console.print(f"[green]Dedup:[/green] {len(result.kept)} kept, {verb} {len(result.removed)}.")


@app.command()
def analyze(ctx: typer.Context) -> None:
    """Analyze downloaded tracks (BPM, key/Camelot, energy, genre, mood)."""
    from selecta.analyze import analyze_tracks, build_analyzer

    app_ctx = _ctx(ctx)
    settings = _settings(app_ctx)
    with _open_db(app_ctx) as db:
        pending = db.tracks_needing_analysis(settings.analysis.analyzer_version)
        if not pending:
            console.print("Nothing to analyze.")
            return
        if app_ctx.dry_run:
            console.print(f"[dim]would analyze {len(pending)} track(s).[/dim]")
            return
        analyzer = build_analyzer(settings, models_dir=app_ctx.paths.models_dir)
        summary = analyze_tracks(db, analyzer)
    console.print(f"[green]Analyzed:[/green] {summary.analyzed} ok, {summary.failed} failed.")


@app.command()
def tag(ctx: typer.Context) -> None:
    """Write analysis into file tags (rekordbox-readable fields)."""
    from selecta.tag import tag_tracks

    app_ctx = _ctx(ctx)
    settings = _settings(app_ctx)
    with _open_db(app_ctx) as db:
        summary = tag_tracks(db, settings, dry_run=app_ctx.dry_run)
    verb = "would tag" if app_ctx.dry_run else "tagged"
    console.print(f"[green]Tag:[/green] {verb} {summary.tagged}, {summary.failed} failed.")


@app.command()
def status(ctx: typer.Context) -> None:
    """Show pipeline state: counts by status, last sync, backlog."""
    app_ctx = _ctx(ctx)
    with _open_db(app_ctx) as db:
        counts = db.status_counts()
        last = db.last_sync_run()

    with _open_db(app_ctx) as db:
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
    if last is not None:
        console.print(
            f"Last sync: run #{last.id} — {last.added} added, {last.failed} failed "
            f"({last.finished_at or 'in progress'})."
        )
    else:
        console.print("No sync runs yet.")


@app.command()
def listen(ctx: typer.Context) -> None:
    """Run the Telegram listener: enqueue tracks sent to your bot (v0.2)."""
    from selecta.telegram import HttpTelegramClient, parse_allowlist, run_listener

    app_ctx = _ctx(ctx)
    secrets = load_secrets(app_ctx.paths.env_file)
    if not secrets.telegram_bot_token:
        console.print(
            "[yellow]No Telegram bot token.[/yellow] Set TELEGRAM_BOT_TOKEN in "
            f"{app_ctx.paths.env_file} (talk to @BotFather to create a bot)."
        )
        raise typer.Exit(code=2)
    allowed = parse_allowlist(secrets.telegram_allowed_chat_ids)
    if not allowed:
        console.print(
            "[yellow]Warning:[/yellow] TELEGRAM_ALLOWED_CHAT_IDS is empty — the bot would "
            "answer anyone. Set your chat ID(s) before exposing the token."
        )
        raise typer.Exit(code=2)

    from selecta.agent import build_resolver

    settings = _settings(app_ctx)
    resolver = build_resolver(settings, api_key=secrets.llm_api_key)
    client = HttpTelegramClient(secrets.telegram_bot_token)
    extra = " (LLM resolver on)" if resolver is not None else ""
    console.print(
        f"[green]Listening[/green] for {len(allowed)} allowed chat(s){extra}. Ctrl-C to stop."
    )
    try:
        with _open_db(app_ctx) as db:
            run_listener(db, client, allowed_chats=allowed, resolver=resolver)
    except KeyboardInterrupt:
        console.print("\nStopped.")


@app.command(name="run")
def run_all(ctx: typer.Context) -> None:
    """Chain sync → poll → drain → dedup → analyze → tag (the scheduler's entrypoint)."""
    console.rule(f"{APP_NAME} run")
    sync(ctx)
    _poll_and_drain(_ctx(ctx))
    dedup(ctx)
    analyze(ctx)
    tag(ctx)


def _poll_and_drain(app_ctx: AppContext) -> None:
    """v0.2 on-the-go ingestion: poll watched playlists, then drain the queue."""
    from selecta.ingest import drain_queue, poll_playlists
    from selecta.library import ingest_tracks
    from selecta.spotify import SpotifyError
    from selecta.sync import SLDL_RELEASE, ensure_sldl

    settings = _settings(app_ctx)
    watchlist = load_watchlist(app_ctx.paths.config_dir)
    secrets = load_secrets(app_ctx.paths.env_file)

    if app_ctx.dry_run:
        with _open_db(app_ctx) as db:
            pending = len(db.queue_by_status("pending"))
        console.print(f"[dim]would poll playlists and drain {pending} queued item(s).[/dim]")
        return

    with _open_db(app_ctx) as db:
        spotify_entries = [e for e in watchlist.entries if "spotify" in e.source.lower()]
        if spotify_entries:
            try:
                poll = poll_playlists(db, watchlist.entries, secrets)
                console.print(
                    f"[green]Polled:[/green] {poll.queued} queued, {poll.duplicates} already had."
                )
            except SpotifyError as exc:
                console.print(f"[yellow]Spotify polling skipped:[/yellow] {exc}")

        if db.queue_by_status("pending"):
            binary = ensure_sldl(
                app_ctx.paths.bin_dir, release=settings.sync.sldl_release or SLDL_RELEASE
            )
            drain = drain_queue(
                db,
                settings,
                secrets,
                binary=binary,
                output_dir=settings.library.path,
                work_dir=app_ctx.paths.data_dir,
            )
            ingest_tracks(db, settings)
            console.print(f"[green]Drained queue:[/green] {drain.done} got, {drain.failed} missed.")


if __name__ == "__main__":
    app()
