# SPDX-License-Identifier: AGPL-3.0-or-later
"""SQLite state store: schema migrations and a typed data-access layer."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

__all__ = [
    "Analysis",
    "Database",
    "QueueItem",
    "QueueStatus",
    "Event",
    "EventKind",
    "Identity",
    "SourceChannel",
    "SyncRun",
    "Track",
    "TrackStatus",
    "connect",
]


class TrackStatus(StrEnum):
    """Lifecycle of a track through the pipeline."""

    DOWNLOADED = "downloaded"
    ANALYZED = "analyzed"
    TAGGED = "tagged"


class QueueStatus(StrEnum):
    """Lifecycle of an on-the-go ingestion request."""

    PENDING = "pending"
    RESOLVING = "resolving"
    ENQUEUED = "enqueued"
    DOWNLOADING = "downloading"
    DONE = "done"
    FAILED = "failed"
    DUPLICATE = "duplicate"


# Statuses that still represent in-flight work (used for pre-search dedup).
_ACTIVE_QUEUE_STATUSES = (
    QueueStatus.PENDING,
    QueueStatus.RESOLVING,
    QueueStatus.ENQUEUED,
    QueueStatus.DOWNLOADING,
)


class SourceChannel(StrEnum):
    """Where an ingestion request (or a track itself) came from."""

    SPOTIFY_POLL = "spotify_poll"
    TELEGRAM = "telegram"
    CLI = "cli"
    SYNC = "sync"
    IMPORT = "import"
    TXT_POLL = "txt_poll"


class EventKind(StrEnum):
    """Library history events (see ``selecta history``)."""

    TRACK_ADDED = "track_added"
    TRACK_REPLACED = "track_replaced"
    TRACK_FORGOTTEN = "track_forgotten"
    MEMBERSHIP_ADDED = "membership_added"
    MEMBERSHIP_REMOVED = "membership_removed"


# --- Row dataclasses (typed views over query results) -------------------


@dataclass(frozen=True)
class Track:
    id: int
    content_hash: str
    filepath: str
    title: str | None
    artist: str | None
    album: str | None
    format: str | None
    status: str
    added_at: str
    isrc: str | None = None
    channel: str = "sync"


@dataclass(frozen=True)
class Identity:
    """Just enough of a row to decide "do we already have this recording?"."""

    id: int
    isrc: str | None
    artist: str | None
    title: str | None


@dataclass(frozen=True)
class Event:
    id: int
    at: str
    kind: str
    track_id: int | None
    title: str | None
    artist: str | None
    detail: str | None


@dataclass(frozen=True)
class Analysis:
    track_id: int
    bpm: float | None
    key: str | None
    camelot: str | None
    genre: str | None
    analyzer_version: str
    analyzed_at: str


@dataclass(frozen=True)
class SyncRun:
    id: int
    started_at: str
    finished_at: str | None
    added: int
    failed: int


@dataclass(frozen=True)
class QueueItem:
    id: int
    source_channel: str
    raw_input: str
    resolved_artist: str | None
    resolved_title: str | None
    spotify_uri: str | None
    status: str
    requested_at: str
    note: str | None
    playlist_id: int | None = None
    isrc: str | None = None


# --- Migrations (append-only; index == position in this list) -----------

# A migration is the tuple of statements it runs. They are executed one at a
# time inside a transaction that also bumps the version, so a migration lands
# whole or not at all. sqlite3.executescript() cannot give that guarantee: it
# issues an implicit COMMIT first and then runs the script's statements in
# autocommit mode, so a script failing halfway left its earlier statements
# committed while the recorded version stayed behind — and the next run replayed
# the migration from the top and died on "duplicate column name", for good.
@dataclass(frozen=True)
class _Migration:
    """One schema step: a name for the log, and the statements it runs."""

    name: str
    statements: tuple[str, ...]

    def apply(self, conn: sqlite3.Connection) -> None:
        for statement in self.statements:
            conn.execute(statement)


_MIGRATIONS: list[_Migration] = []


def _migration(fn: Callable[[], tuple[str, ...]]) -> Callable[[], tuple[str, ...]]:
    """Register a migration; the function's name documents what it does."""
    _MIGRATIONS.append(_Migration(name=fn.__name__, statements=fn()))
    return fn


@_migration
def _m0001_initial() -> tuple[str, ...]:
    return (
        """
        CREATE TABLE tracks (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            content_hash TEXT    NOT NULL UNIQUE,
            filepath     TEXT    NOT NULL,
            title        TEXT,
            artist       TEXT,
            album        TEXT,
            format       TEXT,
            status       TEXT    NOT NULL DEFAULT 'downloaded',
            added_at     TEXT    NOT NULL
        )
        """,
        "CREATE INDEX idx_tracks_status ON tracks(status)",
        """
        CREATE TABLE analysis (
            track_id         INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
            bpm              REAL,
            key              TEXT,
            camelot          TEXT,
            energy           INTEGER,
            genre            TEXT,
            mood             TEXT,
            danceability     REAL,
            analyzer_version TEXT NOT NULL,
            analyzed_at      TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE playlists (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            source      TEXT NOT NULL UNIQUE,
            name        TEXT,
            last_synced TEXT
        )
        """,
        """
        CREATE TABLE playlist_tracks (
            playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
            track_id    INTEGER NOT NULL REFERENCES tracks(id)    ON DELETE CASCADE,
            PRIMARY KEY (playlist_id, track_id)
        )
        """,
        """
        CREATE TABLE sync_runs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at  TEXT NOT NULL,
            finished_at TEXT,
            added       INTEGER NOT NULL DEFAULT 0,
            failed      INTEGER NOT NULL DEFAULT 0
        )
        """,
    )


@_migration
def _m0002_queue() -> tuple[str, ...]:
    # The request queue. Appended as migration #2 so existing v0.1 databases
    # upgrade by running only this step.
    return (
        """
        CREATE TABLE queue (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            source_channel  TEXT NOT NULL,
            raw_input       TEXT NOT NULL,
            resolved_artist TEXT,
            resolved_title  TEXT,
            spotify_uri     TEXT,
            status          TEXT NOT NULL DEFAULT 'pending',
            requested_at    TEXT NOT NULL,
            note            TEXT
        )
        """,
        "CREATE INDEX idx_queue_status ON queue(status)",
    )


@_migration
def _m0003_queue_playlist() -> tuple[str, ...]:
    # Queue rows remember the playlist that requested them, so drained tracks
    # get playlist membership (used by tagging's Grouping field).
    return (
        "ALTER TABLE queue ADD COLUMN playlist_id INTEGER REFERENCES playlists(id)",
    )


@_migration
def _m0004_isrc() -> tuple[str, ...]:
    # ISRC (from Spotify metadata) is the strongest identity for a recording;
    # dedup uses it first and falls back to normalized artist+title.
    return (
        "ALTER TABLE tracks ADD COLUMN isrc TEXT",
        "ALTER TABLE queue  ADD COLUMN isrc TEXT",
        "CREATE INDEX idx_tracks_isrc ON tracks(isrc)",
    )


@_migration
def _m0005_membership_removed() -> tuple[str, ...]:
    # When a track disappears from its Spotify playlist we keep the local file
    # but mark the membership, so 'status' can show "removed from playlist,
    # still local" instead of silently drifting.
    return ("ALTER TABLE playlist_tracks ADD COLUMN removed_at TEXT",)


@_migration
def _m0006_energy_scale() -> tuple[str, ...]:
    # Energy moved from a 1-10 to a 1-5 scale (it IS the star rating now).
    return (
        "UPDATE analysis SET energy = (energy + 1) / 2"
        " WHERE energy IS NOT NULL AND energy > 5",
    )


@_migration
def _m0007_channel_and_events() -> tuple[str, ...]:
    # Track provenance (sync vs import) + an append-only history log. No FK on
    # events.track_id: history must outlive the tracks it describes.
    return (
        "ALTER TABLE tracks ADD COLUMN channel TEXT NOT NULL DEFAULT 'sync'",
        """
        CREATE TABLE events (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            at       TEXT NOT NULL,
            kind     TEXT NOT NULL,
            track_id INTEGER,
            title    TEXT,
            artist   TEXT,
            detail   TEXT
        )
        """,
        "CREATE INDEX idx_events_at ON events(at)",
    )


@_migration
def _m0008_drop_energy_and_mood() -> tuple[str, ...]:
    # Both models were degenerate on a real library: energy only ever produced
    # 3 or 4 of 5, and mood answered "sad" for 186 of 188 tracks. Neither could
    # sort anything, and both cost a model download plus inference per track.
    # See FUTURE.md — the idea returns when there is a signal worth storing.
    return (
        "ALTER TABLE analysis DROP COLUMN energy",
        "ALTER TABLE analysis DROP COLUMN mood",
        "ALTER TABLE analysis DROP COLUMN danceability",
    )


# --- Connection + migration ---------------------------------------------


def _utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# How long a writer waits for a competing one before raising "database is
# locked". A scheduled `run` and a manual CLI invocation overlap routinely, and
# the loser should queue rather than fail the whole pipeline.
_BUSY_TIMEOUT_MS = 10_000


def connect(path: Path | str) -> sqlite3.Connection:
    """Open a connection with foreign keys on and row access by name.

    ``:memory:`` is accepted for tests. The parent directory is created for
    on-disk databases.

    On-disk databases run in WAL mode with ``synchronous=NORMAL``: the pipeline
    writes a row per downloaded, analyzed, and tagged track, and the rollback
    journal's fsync-per-commit dominated bulk ingest. WAL also lets `status`
    read while a `run` writes. Neither pragma applies to ``:memory:``.
    """
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _current_version(conn: sqlite3.Connection) -> int:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    return int(row[0]) if row is not None else 0


def _set_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))


def migrate(conn: sqlite3.Connection) -> int:
    """Apply any pending migrations in order. Returns the resulting version.

    Each migration and its version bump share one transaction: if any statement
    fails, that migration is rolled back whole and the recorded version still
    describes the schema on disk, so the next run retries it cleanly.
    """
    current = _current_version(conn)
    conn.commit()  # the version table's own creation, before any migration runs
    if current < len(_MIGRATIONS):
        _log.info("migrating database schema v%d -> v%d", current, len(_MIGRATIONS))
    for index in range(current, len(_MIGRATIONS)):
        step = _MIGRATIONS[index]
        _log.debug("applying migration %s", step.name)
        try:
            # Explicit BEGIN: sqlite3 only opens an implicit transaction for DML,
            # so the DDL below (every CREATE/ALTER) would otherwise run in
            # autocommit and be impossible to roll back.
            conn.execute("BEGIN")
            step.apply(conn)
            _set_version(conn, index + 1)
            conn.commit()
        except Exception:
            conn.rollback()
            _log.error("migration %s failed; schema left at v%d", step.name, index)
            raise
    return len(_MIGRATIONS)


# --- Data-access layer --------------------------------------------------


class Database:
    """Typed DAL over a SQLite connection. Migrations run on construction."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._batching = False
        migrate(self.conn)

    @classmethod
    def open(cls, path: Path | str) -> Database:
        return cls(connect(path))

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Atomic block: commit on success, roll back on exception."""
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Group many writes into a single transaction.

        Every write below commits on its own, which is right for the one-shot
        CLI paths but wasteful in a loop over a whole feed. Inside this block
        those commits are suppressed and one happens at the end; an exception
        rolls the batch back.

        Only use it where the work is cheap to redo — the caller re-runs the
        whole batch on the next pass. Ingest, analysis, and tagging deliberately
        stay per-row: they move files or spend minutes of CPU, so losing a
        batch's worth would cost more than the commits save.
        """
        if self._batching:  # nested: the outermost block owns the commit
            yield
            return
        self._batching = True
        try:
            yield
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        finally:
            self._batching = False

    def _commit(self) -> None:
        """Commit, unless a :meth:`batch` is in progress and owns the commit."""
        if not self._batching:
            self.conn.commit()

    # -- tracks ----------------------------------------------------------- #

    def upsert_track(
        self,
        *,
        content_hash: str,
        filepath: str,
        title: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        format: str | None = None,
        status: TrackStatus | str = TrackStatus.DOWNLOADED,
        isrc: str | None = None,
        channel: SourceChannel | str = SourceChannel.SYNC,
    ) -> int:
        """Insert a track or update its metadata, keyed by ``content_hash``.

        Idempotent: a second call with the same hash updates mutable metadata
        but preserves the existing ``id``, ``added_at``, ``channel``, and —
        importantly — ``status`` (so re-ingest never demotes an analyzed/tagged
        track). A true insert records a ``track_added`` history event.
        """
        status_val = status.value if isinstance(status, TrackStatus) else status
        channel_val = channel.value if isinstance(channel, SourceChannel) else channel
        existing = self.get_track_by_hash(content_hash)
        cur = self.conn.execute(
            """
            INSERT INTO tracks (content_hash, filepath, title, artist, album, format, status,
                                added_at, isrc, channel)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(content_hash) DO UPDATE SET
                filepath = excluded.filepath,
                title    = COALESCE(excluded.title, tracks.title),
                artist   = COALESCE(excluded.artist, tracks.artist),
                album    = COALESCE(excluded.album, tracks.album),
                format   = COALESCE(excluded.format, tracks.format),
                isrc     = COALESCE(excluded.isrc, tracks.isrc)
            RETURNING id
            """,
            (
                content_hash, filepath, title, artist, album, format, status_val,
                _utcnow(), isrc, channel_val,
            ),
        )
        track_id = int(cur.fetchone()[0])
        if existing is None:
            self.record_event(
                EventKind.TRACK_ADDED,
                track_id=track_id,
                title=title,
                artist=artist,
                detail=f"channel={channel_val}",
            )
        self._commit()
        return track_id

    # -- events ------------------------------------------------------------ #

    def record_event(
        self,
        kind: EventKind | str,
        *,
        track_id: int | None = None,
        title: str | None = None,
        artist: str | None = None,
        detail: str | None = None,
    ) -> int:
        """Append a history event (see ``selecta history``). No implicit commit."""
        kind_val = kind.value if isinstance(kind, EventKind) else kind
        cur = self.conn.execute(
            "INSERT INTO events (at, kind, track_id, title, artist, detail)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (_utcnow(), kind_val, track_id, title, artist, detail),
        )
        return int(cur.lastrowid or 0)

    def events_since(self, since_iso: str) -> list[Event]:
        rows = self.conn.execute(
            "SELECT * FROM events WHERE at >= ? ORDER BY id", (since_iso,)
        ).fetchall()
        return [Event(**dict(row)) for row in rows]

    def get_track(self, track_id: int) -> Track | None:
        row = self.conn.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
        return _to_track(row)

    def fill_track_meta(
        self,
        track_id: int,
        *,
        title: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        isrc: str | None = None,
    ) -> None:
        """Fill in missing title/artist/album/isrc — never overwrites existing values."""
        self.conn.execute(
            """
            UPDATE tracks SET
                title  = COALESCE(title, ?),
                artist = COALESCE(artist, ?),
                album  = COALESCE(album, ?),
                isrc   = COALESCE(isrc, ?)
            WHERE id = ?
            """,
            (title, artist, album, isrc, track_id),
        )
        self._commit()

    def update_track_file(
        self, track_id: int, *, filepath: str, content_hash: str, format: str | None
    ) -> bool:
        """Update a track's file location/hash after ingest (e.g. WAV→FLAC).

        Returns ``True`` on success. If the new ``content_hash`` collides with
        another track (the same content is already ingested), this row is a
        duplicate: it is deleted and ``False`` is returned.
        """
        try:
            self.conn.execute(
                "UPDATE tracks SET filepath = ?, content_hash = ?, format = ? WHERE id = ?",
                (filepath, content_hash, format, track_id),
            )
            self._commit()
            return True
        except sqlite3.IntegrityError:
            self.conn.rollback()
            self.conn.execute("DELETE FROM tracks WHERE id = ?", (track_id,))
            self._commit()
            return False

    def get_track_by_hash(self, content_hash: str) -> Track | None:
        row = self.conn.execute(
            "SELECT * FROM tracks WHERE content_hash = ?", (content_hash,)
        ).fetchone()
        return _to_track(row)

    def delete_track(self, track_id: int) -> None:
        """Remove a track row; analysis and memberships cascade.

        History events deliberately survive — ``events.track_id`` carries no
        foreign key precisely so the log outlives what it describes.
        """
        self.conn.execute("DELETE FROM tracks WHERE id = ?", (track_id,))
        self._commit()

    def set_status(self, track_id: int, status: TrackStatus | str) -> None:
        status_val = status.value if isinstance(status, TrackStatus) else status
        self.conn.execute("UPDATE tracks SET status = ? WHERE id = ?", (status_val, track_id))
        self._commit()

    def tracks_by_status(self, status: TrackStatus | str) -> list[Track]:
        status_val = status.value if isinstance(status, TrackStatus) else status
        rows = self.conn.execute(
            "SELECT * FROM tracks WHERE status = ? ORDER BY id", (status_val,)
        ).fetchall()
        return [t for t in (_to_track(r) for r in rows) if t is not None]

    def status_counts(self) -> dict[str, int]:
        """Map of status -> count, with every known status present (zero-filled)."""
        counts = {s.value: 0 for s in TrackStatus}
        for row in self.conn.execute("SELECT status, COUNT(*) AS n FROM tracks GROUP BY status"):
            counts[row["status"]] = int(row["n"])
        return counts

    # -- analysis --------------------------------------------------------- #

    def record_analysis(
        self,
        track_id: int,
        *,
        analyzer_version: str,
        bpm: float | None = None,
        key: str | None = None,
        camelot: str | None = None,
        genre: str | None = None,
    ) -> None:
        """Insert/replace the single analysis row for a track."""
        self.conn.execute(
            """
            INSERT INTO analysis (track_id, bpm, key, camelot, genre,
                                  analyzer_version, analyzed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(track_id) DO UPDATE SET
                bpm = excluded.bpm, key = excluded.key, camelot = excluded.camelot,
                genre = excluded.genre,
                analyzer_version = excluded.analyzer_version,
                analyzed_at = excluded.analyzed_at
            """,
            (
                track_id, bpm, key, camelot, genre,
                analyzer_version, _utcnow(),
            ),
        )
        self._commit()

    def get_analysis(self, track_id: int) -> Analysis | None:
        row = self.conn.execute(
            "SELECT * FROM analysis WHERE track_id = ?", (track_id,)
        ).fetchone()
        return _to_analysis(row)

    def tracks_needing_analysis(self, analyzer_version: str) -> list[Track]:
        """Downloaded tracks, plus any whose analysis predates the current version."""
        rows = self.conn.execute(
            """
            SELECT t.* FROM tracks t
            LEFT JOIN analysis a ON a.track_id = t.id
            WHERE t.status = ?
               OR a.track_id IS NULL
               OR a.analyzer_version != ?
            ORDER BY t.id
            """,
            (TrackStatus.DOWNLOADED.value, analyzer_version),
        ).fetchall()
        return [t for t in (_to_track(r) for r in rows) if t is not None]

    # -- playlists / membership ------------------------------------------ #

    def upsert_playlist(self, source: str, name: str | None = None) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO playlists (source, name) VALUES (?, ?)
            ON CONFLICT(source) DO UPDATE SET name = COALESCE(excluded.name, playlists.name)
            RETURNING id
            """,
            (source, name),
        )
        playlist_id = int(cur.fetchone()[0])
        self._commit()
        return playlist_id

    def mark_playlist_synced(self, playlist_id: int) -> None:
        self.conn.execute(
            "UPDATE playlists SET last_synced = ? WHERE id = ?", (_utcnow(), playlist_id)
        )
        self._commit()

    def add_membership(self, playlist_id: int, track_id: int) -> None:
        """Record that a track belongs to a playlist (idempotent).

        Re-adding clears any removed-from-playlist marker: the track is back.
        A ``membership_added`` event is recorded only on actual state change
        (new row, or a re-add after removal) — polls re-assert membership on
        every run and must not flood the history.
        """
        prior = self.conn.execute(
            "SELECT removed_at FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
            (playlist_id, track_id),
        ).fetchone()
        self.conn.execute(
            """
            INSERT INTO playlist_tracks (playlist_id, track_id) VALUES (?, ?)
            ON CONFLICT(playlist_id, track_id) DO UPDATE SET removed_at = NULL
            """,
            (playlist_id, track_id),
        )
        if prior is None or prior["removed_at"] is not None:
            self._record_membership_event(EventKind.MEMBERSHIP_ADDED, playlist_id, track_id)
        self._commit()

    def reassign_memberships(self, *, from_track: int, to_track: int) -> None:
        """Move one track's playlist memberships onto another (dedup's keeper).

        ``OR IGNORE`` because both rows may already belong to the same playlist.
        """
        self.conn.execute(
            "UPDATE OR IGNORE playlist_tracks SET track_id = ? WHERE track_id = ?",
            (to_track, from_track),
        )
        self._commit()

    def playlist_names_for_track(self, track_id: int) -> list[str]:
        """Named playlists this track belongs to, for the Comment tag.

        Spotify playlist names carry stray whitespace ("Bamboo set skeleton "),
        so they are stripped here and blanks dropped.
        """
        rows = self.conn.execute(
            """
            SELECT p.name FROM playlists p
            JOIN playlist_tracks pt ON pt.playlist_id = p.id
            WHERE pt.track_id = ? AND p.name IS NOT NULL
            ORDER BY p.name
            """,
            (track_id,),
        ).fetchall()
        return [name for name in (row[0].strip() for row in rows) if name]

    def find_playlist(self, ref: str) -> tuple[int, str] | None:
        """Locate a playlist by exact source, else by unique trimmed name.

        Returns ``(id, display name)`` or ``None``; ambiguous name matches
        return ``None`` rather than guessing.
        """
        row = self.conn.execute(
            "SELECT id, name, source FROM playlists WHERE source = ?", (ref,)
        ).fetchone()
        if row is not None:
            return int(row["id"]), row["name"] or row["source"]
        matches = self.conn.execute(
            "SELECT id, name, source FROM playlists WHERE TRIM(LOWER(name)) = TRIM(LOWER(?))",
            (ref,),
        ).fetchall()
        if len(matches) != 1:
            return None
        return int(matches[0]["id"]), matches[0]["name"] or matches[0]["source"]

    def mark_membership_removed(self, playlist_id: int, track_id: int) -> None:
        """Flag that the playlist no longer contains this track (file stays)."""
        prior = self.conn.execute(
            "SELECT removed_at FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?",
            (playlist_id, track_id),
        ).fetchone()
        self.conn.execute(
            """
            UPDATE playlist_tracks SET removed_at = COALESCE(removed_at, ?)
            WHERE playlist_id = ? AND track_id = ?
            """,
            (_utcnow(), playlist_id, track_id),
        )
        if prior is not None and prior["removed_at"] is None:
            self._record_membership_event(EventKind.MEMBERSHIP_REMOVED, playlist_id, track_id)
        self._commit()

    def _record_membership_event(
        self, kind: EventKind, playlist_id: int, track_id: int
    ) -> None:
        track = self.get_track(track_id)
        name_row = self.conn.execute(
            "SELECT name, source FROM playlists WHERE id = ?", (playlist_id,)
        ).fetchone()
        playlist = (name_row["name"] or name_row["source"]) if name_row else str(playlist_id)
        self.record_event(
            kind,
            track_id=track_id,
            title=track.title if track else None,
            artist=track.artist if track else None,
            detail=playlist,
        )

    def stale_memberships(self) -> list[tuple[str, Track]]:
        """(playlist name, track) pairs removed from their playlist but still local."""
        rows = self.conn.execute(
            """
            SELECT p.name AS playlist_name, t.*
            FROM playlist_tracks pt
            JOIN playlists p ON p.id = pt.playlist_id
            JOIN tracks t ON t.id = pt.track_id
            WHERE pt.removed_at IS NOT NULL
            ORDER BY p.name, t.artist, t.title
            """
        ).fetchall()
        out: list[tuple[str, Track]] = []
        for row in rows:
            d = dict(row)
            name = d.pop("playlist_name") or "(unnamed playlist)"
            track = _to_track_from_dict(d)
            out.append((name, track))
        return out

    def removed_only_tracks(self) -> list[tuple[Track, list[str]]]:
        """Tracks with >=1 removed membership and NO active membership left.

        Returns each track with the ``playlists.source`` of every playlist it
        was removed from — callers decide which sources justify deletion.
        """
        rows = self.conn.execute(
            """
            SELECT t.*, p.source AS playlist_source
            FROM tracks t
            JOIN playlist_tracks pt ON pt.track_id = t.id AND pt.removed_at IS NOT NULL
            JOIN playlists p ON p.id = pt.playlist_id
            WHERE NOT EXISTS (
                SELECT 1 FROM playlist_tracks live
                WHERE live.track_id = t.id AND live.removed_at IS NULL
            )
            ORDER BY t.artist, t.title
            """
        ).fetchall()
        by_id: dict[int, tuple[Track, list[str]]] = {}
        for row in rows:
            d = dict(row)
            source = d.pop("playlist_source")
            entry = by_id.get(d["id"])
            if entry is None:
                by_id[d["id"]] = (_to_track_from_dict(d), [source])
            else:
                entry[1].append(source)
        return list(by_id.values())

    def tracks_in_playlist(self, playlist_id: int) -> list[Track]:
        rows = self.conn.execute(
            """
            SELECT t.* FROM tracks t
            JOIN playlist_tracks pt ON pt.track_id = t.id
            WHERE pt.playlist_id = ? ORDER BY t.id
            """,
            (playlist_id,),
        ).fetchall()
        return [t for t in (_to_track(r) for r in rows) if t is not None]

    # -- sync runs -------------------------------------------------------- #

    def start_sync_run(self) -> int:
        cur = self.conn.execute(
            "INSERT INTO sync_runs (started_at) VALUES (?) RETURNING id", (_utcnow(),)
        )
        run_id = int(cur.fetchone()[0])
        self._commit()
        return run_id

    def finish_sync_run(self, run_id: int, *, added: int, failed: int) -> None:
        self.conn.execute(
            "UPDATE sync_runs SET finished_at = ?, added = ?, failed = ? WHERE id = ?",
            (_utcnow(), added, failed, run_id),
        )
        self._commit()

    def last_sync_run(self) -> SyncRun | None:
        row = self.conn.execute(
            "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return _to_sync_run(row)

    # -- queue ------------------------------------------------------------ #

    def enqueue_raw(
        self,
        *,
        source_channel: SourceChannel | str,
        raw_input: str,
        resolved_artist: str | None = None,
        resolved_title: str | None = None,
        spotify_uri: str | None = None,
        status: QueueStatus | str = QueueStatus.PENDING,
        note: str | None = None,
        playlist_id: int | None = None,
        isrc: str | None = None,
    ) -> int:
        """Insert a queue row and return its id (low-level; dedup lives above)."""
        channel = (
            source_channel.value
            if isinstance(source_channel, SourceChannel)
            else source_channel
        )
        status_val = status.value if isinstance(status, QueueStatus) else status
        cur = self.conn.execute(
            """
            INSERT INTO queue (source_channel, raw_input, resolved_artist, resolved_title,
                               spotify_uri, status, requested_at, note, playlist_id, isrc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (channel, raw_input, resolved_artist, resolved_title, spotify_uri,
             status_val, _utcnow(), note, playlist_id, isrc),
        )
        queue_id = int(cur.fetchone()[0])
        self._commit()
        return queue_id

    def get_queue_item(self, queue_id: int) -> QueueItem | None:
        row = self.conn.execute("SELECT * FROM queue WHERE id = ?", (queue_id,)).fetchone()
        return _to_queue_item(row)

    def queue_by_status(self, status: QueueStatus | str) -> list[QueueItem]:
        status_val = status.value if isinstance(status, QueueStatus) else status
        rows = self.conn.execute(
            "SELECT * FROM queue WHERE status = ? ORDER BY id", (status_val,)
        ).fetchall()
        return [q for q in (_to_queue_item(r) for r in rows) if q is not None]

    def active_queue_items(self) -> list[QueueItem]:
        """Queue rows still representing in-flight work (for pre-search dedup)."""
        placeholders = ", ".join("?" for _ in _ACTIVE_QUEUE_STATUSES)
        rows = self.conn.execute(
            f"SELECT * FROM queue WHERE status IN ({placeholders}) ORDER BY id",
            tuple(s.value for s in _ACTIVE_QUEUE_STATUSES),
        ).fetchall()
        return [q for q in (_to_queue_item(r) for r in rows) if q is not None]

    def set_queue_status(
        self, queue_id: int, status: QueueStatus | str, *, note: str | None = None
    ) -> None:
        status_val = status.value if isinstance(status, QueueStatus) else status
        if note is None:
            self.conn.execute("UPDATE queue SET status = ? WHERE id = ?", (status_val, queue_id))
        else:
            self.conn.execute(
                "UPDATE queue SET status = ?, note = ? WHERE id = ?", (status_val, note, queue_id)
            )
        self._commit()

    def queue_status_counts(self) -> dict[str, int]:
        counts = {s.value: 0 for s in QueueStatus}
        for row in self.conn.execute("SELECT status, COUNT(*) AS n FROM queue GROUP BY status"):
            counts[row["status"]] = int(row["n"])
        return counts

    def all_tracks(self) -> list[Track]:
        rows = self.conn.execute("SELECT * FROM tracks ORDER BY id").fetchall()
        return [t for t in (_to_track(r) for r in rows) if t is not None]

    # -- identity projections (dedup) ------------------------------------- #

    def track_identities(self) -> list[Identity]:
        """``(id, isrc, artist, title)`` for every track.

        Deliberately narrower than :meth:`all_tracks`: pre-search dedup only
        needs identity, and materializing full :class:`Track` rows for the whole
        library on every lookup was the pipeline's hottest query.
        """
        rows = self.conn.execute("SELECT id, isrc, artist, title FROM tracks").fetchall()
        return [Identity(int(r["id"]), r["isrc"], r["artist"], r["title"]) for r in rows]

    def active_queue_identities(self) -> list[Identity]:
        """The same projection over queue rows that still represent in-flight work."""
        placeholders = ", ".join("?" for _ in _ACTIVE_QUEUE_STATUSES)
        rows = self.conn.execute(
            f"SELECT id, isrc, resolved_artist, resolved_title FROM queue"
            f" WHERE status IN ({placeholders})",
            tuple(s.value for s in _ACTIVE_QUEUE_STATUSES),
        ).fetchall()
        return [
            Identity(int(r["id"]), r["isrc"], r["resolved_artist"], r["resolved_title"])
            for r in rows
        ]


# --- Row -> dataclass helpers -------------------------------------------


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _to_track_from_dict(d: dict[str, Any]) -> Track:
    return Track(**d)


def _to_track(row: sqlite3.Row | None) -> Track | None:
    d = _row(row)
    return Track(**d) if d is not None else None


def _to_analysis(row: sqlite3.Row | None) -> Analysis | None:
    d = _row(row)
    return Analysis(**d) if d is not None else None


def _to_sync_run(row: sqlite3.Row | None) -> SyncRun | None:
    d = _row(row)
    return SyncRun(**d) if d is not None else None


def _to_queue_item(row: sqlite3.Row | None) -> QueueItem | None:
    d = _row(row)
    return QueueItem(**d) if d is not None else None
