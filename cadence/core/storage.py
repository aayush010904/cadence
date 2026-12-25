"""SQLite storage, secure filesystem permissions, and cache management (zero GTK/Adw imports)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from cadence.core.models import Playlist, Track


def ensure_secure_dir(path: Path) -> Path:
    """Create directory if needed and enforce 0o700 permissions regardless of umask."""
    target = Path(path)
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target, 0o700)
    return target


def ensure_secure_file(path: Path) -> Path:
    """Enforce 0o600 permissions on an existing file."""
    target = Path(path)
    if target.exists():
        os.chmod(target, 0o600)
    return target


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS tracks (
    video_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    artists_json TEXT NOT NULL,
    album TEXT,
    album_id TEXT,
    duration_sec INTEGER NOT NULL DEFAULT 0,
    thumbnail_url TEXT,
    is_liked INTEGER NOT NULL DEFAULT 0,
    set_video_id TEXT,
    local_path TEXT,
    codec TEXT,
    bitrate INTEGER NOT NULL DEFAULT 0,
    file_size_bytes INTEGER NOT NULL DEFAULT 0,
    is_explicit_download INTEGER NOT NULL DEFAULT 0,
    downloaded_at REAL,
    last_played_at REAL
);

CREATE TABLE IF NOT EXISTS playlists (
    playlist_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT,
    author TEXT,
    thumbnail_url TEXT,
    track_count INTEGER NOT NULL DEFAULT 0,
    is_owned INTEGER NOT NULL DEFAULT 0,
    is_downloaded INTEGER NOT NULL DEFAULT 0,
    synced_at REAL
);

CREATE TABLE IF NOT EXISTS playlist_tracks (
    playlist_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    video_id TEXT NOT NULL,
    title TEXT NOT NULL,
    artists_json TEXT NOT NULL,
    album TEXT,
    album_id TEXT,
    duration_sec INTEGER NOT NULL DEFAULT 0,
    thumbnail_url TEXT,
    set_video_id TEXT,
    PRIMARY KEY (playlist_id, position),
    FOREIGN KEY(playlist_id) REFERENCES playlists(playlist_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_playlist_tracks_video_id
    ON playlist_tracks(video_id);

CREATE TABLE IF NOT EXISTS playback_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    state_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_scrobbles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT,
    listened_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error_at REAL
);
"""


class Storage:
    """Thread-safe SQLite persistence for tracks, downloads, playlists, state, and scrobbles."""

    def __init__(self, data_dir: Path, cache_dir: Path) -> None:
        self.data_dir = ensure_secure_dir(Path(data_dir))
        self.downloads_dir = ensure_secure_dir(self.data_dir / "downloads")
        self.cache_dir = ensure_secure_dir(Path(cache_dir))
        self.artwork_dir = ensure_secure_dir(self.cache_dir / "artwork")
        self.db_path = self.data_dir / "cadence.db"

        if not self.db_path.exists():
            fd = os.open(self.db_path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
        ensure_secure_file(self.db_path)

        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row

        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(_SCHEMA_SQL)
            row = self._conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
            if row is None:
                self._conn.execute("INSERT INTO schema_version (version) VALUES (1)")
            self._conn.commit()
            self._secure_db_files()

    def _secure_db_files(self) -> None:
        ensure_secure_file(self.db_path)
        ensure_secure_file(Path(f"{self.db_path}-wal"))
        ensure_secure_file(Path(f"{self.db_path}-shm"))

    @staticmethod
    def _row_to_track(row: sqlite3.Row) -> Track:
        raw_path = row["local_path"] if "local_path" in row.keys() else None
        local_path = Path(raw_path) if raw_path else None
        return Track(
            video_id=row["video_id"],
            title=row["title"],
            artists=json.loads(row["artists_json"] or "[]"),
            album=row["album"],
            album_id=row["album_id"],
            duration_sec=int(row["duration_sec"] or 0),
            thumbnail_url=row["thumbnail_url"],
            is_liked=bool(row["is_liked"]) if "is_liked" in row.keys() else False,
            set_video_id=row["set_video_id"],
            is_explicit_download=(
                bool(row["is_explicit_download"])
                if "is_explicit_download" in row.keys()
                else False
            ),
            local_path=local_path,
        )

    def _clear_track_download_locked(self, video_id: str) -> None:
        row = self._conn.execute(
            "SELECT local_path FROM tracks WHERE video_id = ?",
            (video_id,),
        ).fetchone()
        if row is not None and row["local_path"]:
            Path(row["local_path"]).unlink(missing_ok=True)

        referenced = self._conn.execute(
            "SELECT 1 FROM playlist_tracks WHERE video_id = ? LIMIT 1",
            (video_id,),
        ).fetchone()
        if referenced is not None:
            self._conn.execute(
                """
                UPDATE tracks
                SET local_path = NULL,
                    codec = NULL,
                    bitrate = 0,
                    file_size_bytes = 0,
                    is_explicit_download = 0,
                    downloaded_at = NULL
                WHERE video_id = ?
                """,
                (video_id,),
            )
        else:
            self._conn.execute("DELETE FROM tracks WHERE video_id = ?", (video_id,))

    def get_local_audio_path(self, video_id: str) -> Path | None:
        """Return existing local audio file Path for video_id, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT local_path FROM tracks WHERE video_id = ?",
                (video_id,),
            ).fetchone()
            if row is None or not row["local_path"]:
                return None
            candidate = Path(row["local_path"])
            return candidate if candidate.is_file() else None

    def get_downloaded_video_ids(self) -> set[str]:
        """Return video_ids that currently have a non-null local_path on disk in one query."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT video_id, local_path FROM tracks WHERE local_path IS NOT NULL AND local_path != ''"
            ).fetchall()
        result: set[str] = set()
        for row in rows:
            raw_path = row["local_path"]
            if raw_path and Path(raw_path).is_file():
                result.add(str(row["video_id"]))
        return result

    def touch_track_played(self, video_id: str, timestamp: float | None = None) -> None:
        """Update last_played_at timestamp for LRU cache ordering."""
        ts = float(time.time() if timestamp is None else timestamp)
        with self._lock:
            self._conn.execute(
                "UPDATE tracks SET last_played_at = ? WHERE video_id = ?",
                (ts, video_id),
            )
            self._conn.commit()
            self._secure_db_files()

    def save_downloaded_track(
        self,
        track: Track,
        file_path: Path,
        codec: str,
        bitrate: int,
        explicit: bool,
    ) -> None:
        """Persist metadata for a downloaded or auto-cached track with 0o600 permissions."""
        resolved_path = Path(file_path)
        ensure_secure_file(resolved_path)
        size_bytes = resolved_path.stat().st_size if resolved_path.exists() else 0
        now = time.time()

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tracks (
                    video_id, title, artists_json, album, album_id, duration_sec,
                    thumbnail_url, is_liked, set_video_id, local_path, codec,
                    bitrate, file_size_bytes, is_explicit_download, downloaded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_id) DO UPDATE SET
                    title = excluded.title,
                    artists_json = excluded.artists_json,
                    album = excluded.album,
                    album_id = excluded.album_id,
                    duration_sec = excluded.duration_sec,
                    thumbnail_url = excluded.thumbnail_url,
                    is_liked = MAX(tracks.is_liked, excluded.is_liked),
                    set_video_id = COALESCE(excluded.set_video_id, tracks.set_video_id),
                    local_path = excluded.local_path,
                    codec = excluded.codec,
                    bitrate = excluded.bitrate,
                    file_size_bytes = excluded.file_size_bytes,
                    is_explicit_download = MAX(
                        tracks.is_explicit_download, excluded.is_explicit_download
                    ),
                    downloaded_at = excluded.downloaded_at
                """,
                (
                    track.video_id,
                    track.title,
                    json.dumps(list(track.artists)),
                    track.album,
                    track.album_id,
                    int(track.duration_sec),
                    track.thumbnail_url,
                    1 if track.is_liked else 0,
                    track.set_video_id,
                    str(resolved_path),
                    codec,
                    int(bitrate),
                    int(size_bytes),
                    1 if explicit else 0,
                    now,
                ),
            )
            self._conn.commit()
            self._secure_db_files()

    def list_downloads(self, explicit_only: bool = True) -> list[Track]:
        """List downloaded tracks (explicit downloads only by default)."""
        with self._lock:
            sql = "SELECT * FROM tracks WHERE local_path IS NOT NULL"
            if explicit_only:
                sql += " AND is_explicit_download = 1"
            sql += " ORDER BY COALESCE(downloaded_at, 0) DESC, title COLLATE NOCASE ASC"
            rows = self._conn.execute(sql).fetchall()
            return [self._row_to_track(row) for row in rows]

    def delete_download(self, video_id: str) -> None:
        """Delete local audio file and clear/remove track record safely."""
        with self._lock:
            self._clear_track_download_locked(video_id)
            self._conn.commit()
            self._secure_db_files()

    def get_auto_cache_bytes(self) -> int:
        """Return total size in bytes of non-explicit auto-cached audio files."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COALESCE(SUM(file_size_bytes), 0) AS total
                FROM tracks
                WHERE local_path IS NOT NULL AND is_explicit_download = 0
                """
            ).fetchone()
            return int(row["total"]) if row is not None else 0

    def get_downloads_bytes(self) -> int:
        """Return total size in bytes of explicit user downloads."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COALESCE(SUM(file_size_bytes), 0) AS total
                FROM tracks
                WHERE local_path IS NOT NULL AND is_explicit_download = 1
                """
            ).fetchone()
            return int(row["total"]) if row is not None else 0

    def clear_auto_cache(
        self,
        protected_video_ids: set[str] | frozenset[str] = frozenset(),
    ) -> int:
        """Evict all unprotected auto-cached tracks."""
        return self.evict_auto_cache(max_bytes=0, protected_video_ids=protected_video_ids)

    def evict_auto_cache(
        self,
        max_bytes: int,
        protected_video_ids: set[str] | frozenset[str] = frozenset(),
    ) -> int:
        """Evict oldest auto-cached tracks until size <= max_bytes (never explicit/protected)."""
        with self._lock:
            total = self.get_auto_cache_bytes()
            if max_bytes > 0 and total <= max_bytes:
                return 0

            rows = self._conn.execute(
                """
                SELECT video_id, file_size_bytes
                FROM tracks
                WHERE local_path IS NOT NULL AND is_explicit_download = 0
                ORDER BY COALESCE(last_played_at, downloaded_at, 0) ASC,
                         COALESCE(downloaded_at, 0) ASC,
                         video_id ASC
                """
            ).fetchall()

            evicted = 0
            for row in rows:
                if max_bytes > 0 and total <= max_bytes:
                    break
                vid = row["video_id"]
                if vid in protected_video_ids:
                    continue
                size = int(row["file_size_bytes"] or 0)
                self._clear_track_download_locked(vid)
                total = max(0, total - size)
                evicted += 1

            if evicted > 0:
                self._conn.commit()
                self._secure_db_files()
            return evicted

    def save_playback_state(self, state: dict[str, Any]) -> None:
        """Persist serialized playback queue and position."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO playback_state (id, state_json, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (json.dumps(state), time.time()),
            )
            self._conn.commit()
            self._secure_db_files()

    def load_playback_state(self) -> dict[str, Any] | None:
        """Load persisted playback state if present."""
        with self._lock:
            row = self._conn.execute(
                "SELECT state_json FROM playback_state WHERE id = 1"
            ).fetchone()
            if row is None:
                return None
            data = json.loads(row["state_json"])
            return data if isinstance(data, dict) else None

    def enqueue_scrobble(
        self,
        video_id: str,
        title: str,
        artist: str,
        album: str | None,
        listened_at: int,
    ) -> int:
        """Queue a pending ListenBrainz scrobble and return its row id."""
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO pending_scrobbles (video_id, title, artist, album, listened_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (video_id, title, artist, album, int(listened_at)),
            )
            self._conn.commit()
            self._secure_db_files()
            return int(cur.lastrowid)

    @staticmethod
    def _row_to_scrobble(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "video_id": row["video_id"],
            "title": row["title"],
            "artist": row["artist"],
            "album": row["album"],
            "listened_at": int(row["listened_at"]),
            "attempts": int(row["attempts"]),
            "last_error_at": row["last_error_at"],
        }

    def list_pending_scrobbles(self, limit: int = 50) -> list[dict[str, Any]]:
        """List pending scrobbles ordered chronologically."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, video_id, title, artist, album, listened_at, attempts, last_error_at
                FROM pending_scrobbles
                ORDER BY listened_at ASC, id ASC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            return [self._row_to_scrobble(row) for row in rows]

    def mark_scrobble_sent(self, row_id: int) -> None:
        """Remove a successfully submitted scrobble from the queue."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM pending_scrobbles WHERE id = ?",
                (int(row_id),),
            )
            self._conn.commit()
            self._secure_db_files()

    def mark_scrobble_failed(self, row_id: int) -> None:
        """Increment retry count and record failure timestamp for a pending scrobble."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE pending_scrobbles
                SET attempts = attempts + 1,
                    last_error_at = ?
                WHERE id = ?
                """,
                (time.time(), int(row_id)),
            )
            self._conn.commit()
            self._secure_db_files()

    def pop_pending_scrobbles(self, limit: int = 50) -> list[dict[str, Any]]:
        """Atomically fetch and remove up to `limit` pending scrobbles."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, video_id, title, artist, album, listened_at, attempts, last_error_at
                FROM pending_scrobbles
                ORDER BY listened_at ASC, id ASC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            if not rows:
                return []
            ids = [int(row["id"]) for row in rows]
            placeholders = ",".join("?" for _ in ids)
            self._conn.execute(
                f"DELETE FROM pending_scrobbles WHERE id IN ({placeholders})",
                ids,
            )
            self._conn.commit()
            self._secure_db_files()
            return [self._row_to_scrobble(row) for row in rows]

    def sync_downloaded_playlist(
        self,
        playlist: Playlist,
        remote_tracks: list[Track],
    ) -> tuple[list[Track], list[str]]:
        """Diff and persist downloaded playlist membership; return (to_download, removed_ids)."""
        with self._lock:
            existing_rows = self._conn.execute(
                """
                SELECT video_id
                FROM playlist_tracks
                WHERE playlist_id = ?
                ORDER BY position ASC
                """,
                (playlist.playlist_id,),
            ).fetchall()
            old_ids_ordered: list[str] = []
            seen_old: set[str] = set()
            for row in existing_rows:
                vid = row["video_id"]
                if vid not in seen_old:
                    seen_old.add(vid)
                    old_ids_ordered.append(vid)

            remote_id_set = {t.video_id for t in remote_tracks}
            removed_ids = [vid for vid in old_ids_ordered if vid not in remote_id_set]

            self._conn.execute(
                """
                INSERT INTO playlists (
                    playlist_id, title, description, author, thumbnail_url,
                    track_count, is_owned, is_downloaded, synced_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(playlist_id) DO UPDATE SET
                    title = excluded.title,
                    description = excluded.description,
                    author = excluded.author,
                    thumbnail_url = excluded.thumbnail_url,
                    track_count = excluded.track_count,
                    is_owned = excluded.is_owned,
                    is_downloaded = 1,
                    synced_at = excluded.synced_at
                """,
                (
                    playlist.playlist_id,
                    playlist.title,
                    playlist.description,
                    playlist.author,
                    playlist.thumbnail_url,
                    len(remote_tracks),
                    1 if playlist.is_owned else 0,
                    time.time(),
                ),
            )

            self._conn.execute(
                "DELETE FROM playlist_tracks WHERE playlist_id = ?",
                (playlist.playlist_id,),
            )

            self._conn.executemany(
                """
                INSERT INTO playlist_tracks (
                    playlist_id, position, video_id, title, artists_json,
                    album, album_id, duration_sec, thumbnail_url, set_video_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        playlist.playlist_id,
                        idx,
                        track.video_id,
                        track.title,
                        json.dumps(list(track.artists)),
                        track.album,
                        track.album_id,
                        int(track.duration_sec),
                        track.thumbnail_url,
                        track.set_video_id,
                    )
                    for idx, track in enumerate(remote_tracks)
                ],
            )

            to_download: list[Track] = []
            seen_missing: set[str] = set()
            for track in remote_tracks:
                if track.video_id in seen_missing:
                    continue
                if self.get_local_audio_path(track.video_id) is None:
                    seen_missing.add(track.video_id)
                    to_download.append(track)

            self._conn.commit()
            self._secure_db_files()
            return to_download, removed_ids

    def list_downloaded_playlists(self) -> list[Playlist]:
        """Return all playlists marked as downloaded along with their tracks."""
        with self._lock:
            pl_rows = self._conn.execute(
                """
                SELECT *
                FROM playlists
                WHERE is_downloaded = 1
                ORDER BY title COLLATE NOCASE ASC
                """
            ).fetchall()

            playlists: list[Playlist] = []
            for pl_row in pl_rows:
                track_rows = self._conn.execute(
                    """
                    SELECT pt.video_id, pt.title, pt.artists_json, pt.album, pt.album_id,
                           pt.duration_sec, pt.thumbnail_url, pt.set_video_id,
                           t.local_path, t.is_explicit_download, t.is_liked
                    FROM playlist_tracks pt
                    LEFT JOIN tracks t ON t.video_id = pt.video_id
                    WHERE pt.playlist_id = ?
                    ORDER BY pt.position ASC
                    """,
                    (pl_row["playlist_id"],),
                ).fetchall()

                tracks: list[Track] = []
                for tr in track_rows:
                    local_path = Path(tr["local_path"]) if tr["local_path"] else None
                    if local_path is not None and not local_path.is_file():
                        local_path = None
                    tracks.append(
                        Track(
                            video_id=tr["video_id"],
                            title=tr["title"],
                            artists=json.loads(tr["artists_json"] or "[]"),
                            album=tr["album"],
                            album_id=tr["album_id"],
                            duration_sec=int(tr["duration_sec"] or 0),
                            thumbnail_url=tr["thumbnail_url"],
                            is_liked=bool(tr["is_liked"]) if tr["is_liked"] is not None else False,
                            set_video_id=tr["set_video_id"],
                            is_explicit_download=(
                                bool(tr["is_explicit_download"])
                                if tr["is_explicit_download"] is not None
                                else False
                            ),
                            local_path=local_path,
                        )
                    )

                playlists.append(
                    Playlist(
                        playlist_id=pl_row["playlist_id"],
                        title=pl_row["title"],
                        description=pl_row["description"],
                        author=pl_row["author"],
                        thumbnail_url=pl_row["thumbnail_url"],
                        track_count=len(tracks) or int(pl_row["track_count"] or 0),
                        tracks=tracks,
                        is_owned=bool(pl_row["is_owned"]),
                        is_downloaded=True,
                    )
                )
            return playlists

    def close(self) -> None:
        """Checkpoint WAL, enforce 0o600 permissions, and close SQLite connection."""
        with self._lock:
            if self._closed:
                return
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.Error:
                pass
            self._secure_db_files()
            self._conn.close()
            self._closed = True
            self._secure_db_files()
