# SPDX-License-Identifier: AGPL-3.0-or-later
"""SQLite state store: the ledger of Spotify tracks and the files selecta downloaded.

Every row in ``tracks`` is one recording, identified by Spotify metadata. It is
born ``wanted`` when a watched playlist lists it, becomes ``downloaded`` when
sockseek delivers a file, and ``ready`` once that file is tagged and placed in
the library. Files selecta did not download never appear here: the library
folder may hold anything else, and none of it is selecta's business.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from selecta import APP_NAME

if TYPE_CHECKING:
    from selecta.spotify import SpotifyTrack

_log = logging.getLogger(__name__)

__all__ = [
    "Database",
    "Event",
    "EventKind",
    "Identity",
    "SchemaError",
    "SyncRun",
    "Track",
    "TrackStatus",
    "connect",
]


class SchemaError(RuntimeError):
    """The database on disk was written by an incompatible version."""


class TrackStatus(StrEnum):
    """Lifecycle of a track."""

    WANTED = "wanted"  # listed on Spotify, no file yet
    DOWNLOADED = "downloaded"  # sockseek delivered a file; not yet tagged and placed
    READY = "ready"  # tagged with Spotify metadata, sitting in the library


class EventKind(StrEnum):
    """Library history events (see ``selecta history``)."""

    TRACK_ADDED = "track_added"
    TRACK_REPLACED = "track_replaced"
    TRACK_FORGOTTEN = "track_forgotten"
    TRACK_REQUEUED = "track_requeued"
    MEMBERSHIP_ADDED = "membership_added"
    MEMBERSHIP_REMOVED = "membership_removed"


# --- Row dataclasses (typed views over query results) -------------------


@dataclass(frozen=True)
class Track:
    id: int
    spotify_id: str
    isrc: str | None
    artist: str  # primary artist — the dedup key and the search query
    artists: str  # every credited artist, for tags and file names
    title: str
    album: str | None
    duration_ms: int | None
    status: str
    manual: bool
    filepath: str | None
    content_hash: str | None
    format: str | None
    attempts: int
    note: str | None
    added_at: str
    downloaded_at: str | None

    @property
    def label(self) -> str:
        return f"{self.artists} - {self.title}"


@dataclass(frozen=True)
class Identity:
    """Just enough of a row to decide "do we already have this recording?"."""

    id: int
    spotify_id: str
    isrc: str | None
    artist: str
    title: str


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
class SyncRun:
    id: int
    started_at: str
    finished_at: str | None
    added: int
    failed: int


# --- Schema -------------------------------------------------------------

# A migration is the tuple of statements it runs. They are executed one at a
# time inside a transaction that also bumps the version, so a migration lands
# whole or not at all (sqlite3.executescript() would commit halfway).
_MIGRATIONS: list[tuple[str, tuple[str, ...]]] = []


def _migration(fn: Callable[[], tuple[str, ...]]) -> Callable[[], tuple[str, ...]]:
    """Register a migration; the function's name documents what it does."""
    _MIGRATIONS.append((fn.__name__, fn()))
    return fn


@_migration
def _m0001_spotify_ledger() -> tuple[str, ...]:
    return (
        """
        CREATE TABLE tracks (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            spotify_id    TEXT    NOT NULL UNIQUE,
            isrc          TEXT,
            artist        TEXT    NOT NULL,
            artists       TEXT    NOT NULL,
            title         TEXT    NOT NULL,
            album         TEXT,
            duration_ms   INTEGER,
            status        TEXT    NOT NULL DEFAULT 'wanted',
            manual        INTEGER NOT NULL DEFAULT 0,
            filepath      TEXT,
            content_hash  TEXT    UNIQUE,
            format        TEXT,
            attempts      INTEGER NOT NULL DEFAULT 0,
            note          TEXT,
            added_at      TEXT    NOT NULL,
            downloaded_at TEXT
        )
        """,
        "CREATE INDEX idx_tracks_status ON tracks(status)",
        "CREATE INDEX idx_tracks_isrc ON tracks(isrc)",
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
            removed_at  TEXT,
            PRIMARY KEY (playlist_id, track_id)
        )
        """,
        """
        CREATE TABLE sync_runs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at  TEXT    NOT NULL,
            finished_at TEXT,
            added       INTEGER NOT NULL DEFAULT 0,
            failed      INTEGER NOT NULL DEFAULT 0
        )
        """,
        # No FK on events.track_id: history must outlive the tracks it describes.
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


# --- Connection + migration ---------------------------------------------


def _utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# How long a writer waits for a competing one before raising "database is
# locked". A scheduled `run` and a manual `status` overlap routinely.
_BUSY_TIMEOUT_MS = 10_000


def connect(path: Path | str) -> sqlite3.Connection:
    """Open a connection with foreign keys on and row access by name.

    ``:memory:`` is accepted for tests. On-disk databases run in WAL mode so
    `status` can read while a `run` writes.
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


def migrate(conn: sqlite3.Connection) -> int:
    """Apply any pending migrations in order. Returns the resulting version."""
    current = _current_version(conn)
    conn.commit()
    if current > len(_MIGRATIONS):
        raise SchemaError(
            f"This database uses schema v{current}, written by an older {APP_NAME} that "
            "tracked analysis and imported files. It cannot be upgraded in place: "
            "move pipeline.db aside and run again to start a fresh ledger."
        )
    for index in range(current, len(_MIGRATIONS)):
        name, statements = _MIGRATIONS[index]
        _log.debug("applying migration %s", name)
        try:
            # Explicit BEGIN: sqlite3 only opens implicit transactions for DML,
            # so the DDL would otherwise autocommit and be impossible to roll back.
            conn.execute("BEGIN")
            for statement in statements:
                conn.execute(statement)
            conn.execute("DELETE FROM schema_version")
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (index + 1,))
            conn.commit()
        except Exception:
            conn.rollback()
            _log.error("migration %s failed; schema left at v%d", name, index)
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
    def batch(self) -> Iterator[None]:
        """Group many writes into one transaction (rolled back on error).

        Only for work that is cheap to redo — a playlist poll is re-derived
        from the next listing. Anything that moves files stays per-row.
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
        if not self._batching:
            self.conn.commit()

    # -- tracks ----------------------------------------------------------- #

    def add_wanted(self, track: SpotifyTrack, *, manual: bool = False) -> int:
        """Record a Spotify track we want a file for. Returns its id."""
        cur = self.conn.execute(
            """
            INSERT INTO tracks (spotify_id, isrc, artist, artists, title, album,
                                duration_ms, manual, added_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                track.spotify_id, track.isrc, track.artist, track.artists_display,
                track.title, track.album, track.duration_ms, int(manual), _utcnow(),
            ),
        )
        track_id = int(cur.fetchone()[0])
        self._commit()
        return track_id

    def get_track(self, track_id: int) -> Track | None:
        row = self.conn.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
        return _to_track(row)

    def all_tracks(self) -> list[Track]:
        rows = self.conn.execute("SELECT * FROM tracks ORDER BY id").fetchall()
        return [_track(r) for r in rows]

    def tracks_by_status(self, status: TrackStatus) -> list[Track]:
        rows = self.conn.execute(
            "SELECT * FROM tracks WHERE status = ? ORDER BY id", (status.value,)
        ).fetchall()
        return [_track(r) for r in rows]

    def status_counts(self) -> dict[str, int]:
        """Map of status -> count, every status present (zero-filled)."""
        counts = {s.value: 0 for s in TrackStatus}
        for row in self.conn.execute("SELECT status, COUNT(*) AS n FROM tracks GROUP BY status"):
            counts[row["status"]] = int(row["n"])
        return counts

    def missed_tracks(self) -> list[Track]:
        """Wanted tracks that at least one download attempt failed to find."""
        rows = self.conn.execute(
            "SELECT * FROM tracks WHERE status = ? AND attempts > 0 ORDER BY artist, title",
            (TrackStatus.WANTED.value,),
        ).fetchall()
        return [_track(r) for r in rows]

    def identities(self) -> list[Identity]:
        """The identity projection of every row, for pre-download matching."""
        rows = self.conn.execute(
            "SELECT id, spotify_id, isrc, artist, title FROM tracks"
        ).fetchall()
        return [
            Identity(int(r["id"]), r["spotify_id"], r["isrc"], r["artist"], r["title"])
            for r in rows
        ]

    def fill_isrc(self, track_id: int, isrc: str | None) -> None:
        """Backfill an ISRC the row lacks (never overwrites)."""
        if isrc:
            self.conn.execute(
                "UPDATE tracks SET isrc = COALESCE(isrc, ?) WHERE id = ?", (isrc, track_id)
            )
            self._commit()

    def set_manual(self, track_id: int) -> None:
        """Mark a track as requested by hand: ``prune`` never deletes it."""
        self.conn.execute("UPDATE tracks SET manual = 1 WHERE id = ?", (track_id,))
        self._commit()

    def record_attempt(self, track_id: int, note: str) -> None:
        """A download attempt came back empty-handed; the track stays wanted."""
        self.conn.execute(
            "UPDATE tracks SET attempts = attempts + 1, note = ? WHERE id = ?",
            (note, track_id),
        )
        self._commit()

    def record_download(
        self, track_id: int, *, filepath: str, content_hash: str, format: str | None
    ) -> bool:
        """sockseek delivered ``filepath`` for this track.

        Returns ``False`` without changing anything if another track already
        owns these exact bytes — two Spotify entries resolved to one file.
        """
        try:
            self.conn.execute(
                """
                UPDATE tracks SET status = ?, filepath = ?, content_hash = ?, format = ?,
                                  note = NULL, downloaded_at = ?
                WHERE id = ?
                """,
                (TrackStatus.DOWNLOADED.value, filepath, content_hash, format,
                 _utcnow(), track_id),
            )
        except sqlite3.IntegrityError:
            self.conn.rollback()
            return False
        self._commit()
        return True

    def owner_of_hash(self, content_hash: str) -> Track | None:
        row = self.conn.execute(
            "SELECT * FROM tracks WHERE content_hash = ?", (content_hash,)
        ).fetchone()
        return _to_track(row)

    def mark_ready(self, track_id: int, *, filepath: str, content_hash: str) -> None:
        """The file is tagged and in place: the track is part of the library."""
        self.conn.execute(
            "UPDATE tracks SET status = ?, filepath = ?, content_hash = ? WHERE id = ?",
            (TrackStatus.READY.value, filepath, content_hash, track_id),
        )
        track = self.get_track(track_id)
        if track is not None:
            self.record_event(
                EventKind.TRACK_ADDED, track_id=track_id, title=track.title,
                artist=track.artists, detail=track.format,
            )
        self._commit()

    def requeue(self, track_id: int, reason: str) -> None:
        """Forget the file and want the track again (its file went missing)."""
        track = self.get_track(track_id)
        self.conn.execute(
            """
            UPDATE tracks SET status = ?, filepath = NULL, content_hash = NULL,
                              format = NULL, downloaded_at = NULL, note = ?
            WHERE id = ?
            """,
            (TrackStatus.WANTED.value, reason, track_id),
        )
        if track is not None:
            self.record_event(
                EventKind.TRACK_REQUEUED, track_id=track_id, title=track.title,
                artist=track.artists, detail=reason,
            )
        self._commit()

    def delete_track(self, track_id: int) -> None:
        """Remove a track row; memberships cascade, history events survive."""
        self.conn.execute("DELETE FROM tracks WHERE id = ?", (track_id,))
        self._commit()

    def drop_unwanted(self) -> int:
        """Delete wanted rows nothing wants any more: no file, no live playlist.

        A track removed from its playlist before it was ever found has nothing
        on disk to keep, so there is no point searching for it again.
        """
        cur = self.conn.execute(
            """
            DELETE FROM tracks
            WHERE status = ? AND manual = 0
              AND NOT EXISTS (
                  SELECT 1 FROM playlist_tracks pt
                  WHERE pt.track_id = tracks.id AND pt.removed_at IS NULL
              )
            """,
            (TrackStatus.WANTED.value,),
        )
        self._commit()
        return cur.rowcount

    def is_wanted_by_anyone(self, track_id: int) -> bool:
        """Manual, or still in at least one playlist."""
        row = self.conn.execute(
            """
            SELECT manual OR EXISTS (
                SELECT 1 FROM playlist_tracks pt
                WHERE pt.track_id = t.id AND pt.removed_at IS NULL
            ) FROM tracks t WHERE t.id = ?
            """,
            (track_id,),
        ).fetchone()
        return bool(row and row[0])

    # -- events ----------------------------------------------------------- #

    def record_event(
        self,
        kind: EventKind,
        *,
        track_id: int | None = None,
        title: str | None = None,
        artist: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Append a history event. No implicit commit."""
        self.conn.execute(
            "INSERT INTO events (at, kind, track_id, title, artist, detail)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (_utcnow(), kind.value, track_id, title, artist, detail),
        )

    def events_since(self, since_iso: str) -> list[Event]:
        rows = self.conn.execute(
            "SELECT * FROM events WHERE at >= ? ORDER BY id", (since_iso,)
        ).fetchall()
        return [Event(**dict(row)) for row in rows]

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

    def find_playlist(self, ref: str) -> tuple[int, str] | None:
        """Locate a playlist by exact source, else by unique trimmed name."""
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

    def add_membership(self, playlist_id: int, track_id: int) -> None:
        """Record that a track is in a playlist (idempotent; clears a removal)."""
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
        # Polls re-assert every membership each run; only a real change is history.
        if prior is None or prior["removed_at"] is not None:
            self._membership_event(EventKind.MEMBERSHIP_ADDED, playlist_id, track_id)
        self._commit()

    def mark_membership_removed(self, playlist_id: int, track_id: int) -> None:
        """Flag that the playlist no longer lists this track (any file stays)."""
        cur = self.conn.execute(
            """
            UPDATE playlist_tracks SET removed_at = ?
            WHERE playlist_id = ? AND track_id = ? AND removed_at IS NULL
            """,
            (_utcnow(), playlist_id, track_id),
        )
        if cur.rowcount:
            self._membership_event(EventKind.MEMBERSHIP_REMOVED, playlist_id, track_id)
        self._commit()

    def reassign_memberships(self, *, from_track: int, to_track: int) -> None:
        """Move one track's memberships onto another (dedup's keeper)."""
        self.conn.execute(
            "UPDATE OR IGNORE playlist_tracks SET track_id = ? WHERE track_id = ?",
            (to_track, from_track),
        )
        self._commit()

    def _membership_event(self, kind: EventKind, playlist_id: int, track_id: int) -> None:
        track = self.get_track(track_id)
        row = self.conn.execute(
            "SELECT name, source FROM playlists WHERE id = ?", (playlist_id,)
        ).fetchone()
        playlist = (row["name"] or row["source"]) if row else str(playlist_id)
        self.record_event(
            kind,
            track_id=track_id,
            title=track.title if track else None,
            artist=track.artists if track else None,
            detail=playlist.strip(),
        )

    def tracks_in_playlist(self, playlist_id: int, *, active_only: bool = False) -> list[Track]:
        live = " AND pt.removed_at IS NULL" if active_only else ""
        rows = self.conn.execute(
            f"""
            SELECT t.* FROM tracks t
            JOIN playlist_tracks pt ON pt.track_id = t.id
            WHERE pt.playlist_id = ?{live} ORDER BY t.id
            """,
            (playlist_id,),
        ).fetchall()
        return [_track(r) for r in rows]

    def stale_memberships(self) -> list[tuple[str, Track]]:
        """(playlist name, track): files whose playlist dropped them."""
        rows = self.conn.execute(
            """
            SELECT COALESCE(p.name, p.source) AS playlist_name, t.*
            FROM playlist_tracks pt
            JOIN playlists p ON p.id = pt.playlist_id
            JOIN tracks t ON t.id = pt.track_id
            WHERE pt.removed_at IS NOT NULL AND t.status = 'ready'
            ORDER BY playlist_name, t.artist, t.title
            """
        ).fetchall()
        out: list[tuple[str, Track]] = []
        for row in rows:
            d = dict(row)
            name = d.pop("playlist_name").strip()
            out.append((name, _track_from_dict(d)))
        return out

    def prunable_tracks(self) -> list[Track]:
        """Downloaded, not manual, and dropped by every playlist that had them."""
        rows = self.conn.execute(
            """
            SELECT t.* FROM tracks t
            WHERE t.status != 'wanted' AND t.manual = 0
              AND EXISTS (SELECT 1 FROM playlist_tracks pt WHERE pt.track_id = t.id)
              AND NOT EXISTS (
                  SELECT 1 FROM playlist_tracks pt
                  WHERE pt.track_id = t.id AND pt.removed_at IS NULL
              )
            ORDER BY t.artist, t.title
            """
        ).fetchall()
        return [_track(r) for r in rows]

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
        row = self.conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
        return SyncRun(**dict(row)) if row is not None else None


# --- Row -> dataclass helpers -------------------------------------------


def _track_from_dict(d: dict[str, Any]) -> Track:
    d["manual"] = bool(d["manual"])
    return Track(**d)


def _track(row: sqlite3.Row) -> Track:
    return _track_from_dict(dict(row))


def _to_track(row: sqlite3.Row | None) -> Track | None:
    return _track(row) if row is not None else None
