"""Core domain models for Cadence (headless, zero GTK/Adw imports)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class RepeatMode(str, Enum):
    """Playback repeat mode."""

    OFF = "off"
    ALL = "all"
    ONE = "one"


class AudioQuality(str, Enum):
    """Stream and download audio quality presets."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    BEST = "best"


@dataclass(slots=True)
class Track:
    """Represents a YouTube Music song or track."""

    video_id: str
    title: str
    artists: list[str] = field(default_factory=list)
    artist_ids: list[str | None] = field(default_factory=list)
    album: str | None = None
    album_id: str | None = None
    duration_sec: int = 0
    thumbnail_url: str | None = None
    is_liked: bool = False
    set_video_id: str | None = None
    is_explicit_download: bool = False
    local_path: Path | None = None

    @property
    def artist_display(self) -> str:
        """Return comma-separated artist names or 'Unknown Artist'."""
        cleaned = [a for a in self.artists if a]
        return ", ".join(cleaned) if cleaned else "Unknown Artist"

    @property
    def artist_pairs(self) -> list[tuple[str, str | None]]:
        """Return (name, channel_id_or_None) tuples for each credited artist."""
        pairs: list[tuple[str, str | None]] = []
        for idx, name in enumerate(self.artists):
            if not name:
                continue
            cid = self.artist_ids[idx] if idx < len(self.artist_ids) else None
            pairs.append((name, cid or None))
        return pairs

    def to_dict(self) -> dict[str, Any]:
        """Serialize track to a JSON-compatible dictionary."""
        return {
            "video_id": self.video_id,
            "title": self.title,
            "artists": list(self.artists),
            "artist_ids": list(self.artist_ids),
            "album": self.album,
            "album_id": self.album_id,
            "duration_sec": int(self.duration_sec),
            "thumbnail_url": self.thumbnail_url,
            "is_liked": bool(self.is_liked),
            "set_video_id": self.set_video_id,
            "is_explicit_download": bool(self.is_explicit_download),
            "local_path": str(self.local_path) if self.local_path is not None else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Track:
        """Deserialize track from a dictionary."""
        raw_local_path = data.get("local_path")
        raw_artist_ids = data.get("artist_ids") or []
        return cls(
            video_id=str(data["video_id"]),
            title=str(data.get("title", "")),
            artists=[str(a) for a in (data.get("artists") or [])],
            artist_ids=[str(cid) if cid else None for cid in raw_artist_ids],
            album=data.get("album"),
            album_id=data.get("album_id"),
            duration_sec=int(data.get("duration_sec") or 0),
            thumbnail_url=data.get("thumbnail_url"),
            is_liked=bool(data.get("is_liked", False)),
            set_video_id=data.get("set_video_id"),
            is_explicit_download=bool(data.get("is_explicit_download", False)),
            local_path=Path(raw_local_path) if raw_local_path else None,
        )


@dataclass(slots=True)
class Album:
    """Represents a YouTube Music album."""

    browse_id: str
    title: str
    artists: list[str] = field(default_factory=list)
    artist_ids: list[str | None] = field(default_factory=list)
    year: str | None = None
    thumbnail_url: str | None = None
    tracks: list[Track] = field(default_factory=list)
    is_saved: bool = False
    audio_playlist_id: str | None = None
    description: str | None = None
    duration_text: str | None = None


@dataclass(slots=True)
class Artist:
    """Represents a YouTube Music artist."""

    channel_id: str
    name: str
    thumbnail_url: str | None = None
    subscribers: str | None = None
    monthly_audience: str | None = None
    description: str | None = None
    top_songs: list[Track] = field(default_factory=list)
    albums: list[Album] = field(default_factory=list)
    studio_albums: list[Album] = field(default_factory=list)
    singles: list[Album] = field(default_factory=list)
    related_artists: list[Artist] = field(default_factory=list)
    is_subscribed: bool = False


@dataclass(slots=True)
class Playlist:
    """Represents a YouTube Music playlist."""

    playlist_id: str
    title: str
    description: str | None = None
    author: str | None = None
    thumbnail_url: str | None = None
    track_count: int = 0
    tracks: list[Track] = field(default_factory=list)
    is_owned: bool = False
    is_downloaded: bool = False


@dataclass(slots=True)
class Shelf:
    """Represents a Home or Explore shelf."""

    title: str
    items: list[Track | Album | Playlist | Artist] = field(default_factory=list)


@dataclass(slots=True)
class SearchResults:
    """Aggregated search results across categories."""

    songs: list[Track] = field(default_factory=list)
    albums: list[Album] = field(default_factory=list)
    artists: list[Artist] = field(default_factory=list)
    playlists: list[Playlist] = field(default_factory=list)


@dataclass(slots=True)
class LyricLine:
    """A single timestamped lyric line."""

    time_sec: float
    text: str


@dataclass(slots=True)
class Lyrics:
    """Synced or plain-text lyrics for a track."""

    synced_lines: list[LyricLine] = field(default_factory=list)
    plain_text: str | None = None
    source: str = "ytm"

    @property
    def is_synced(self) -> bool:
        """Return True if timestamped lines are available."""
        return bool(self.synced_lines)


@dataclass(slots=True)
class AccountInfo:
    """Authenticated YouTube Music account summary."""

    account_name: str
    channel_handle: str | None = None
    avatar_url: str | None = None
