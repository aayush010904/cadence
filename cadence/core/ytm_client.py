"""YouTube Music API adapter using ytmusicapi (zero GTK/Adw imports)."""

from __future__ import annotations

import logging
import re
import threading
from typing import Any, Callable

import requests
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicError, YTMusicServerError, YTMusicUserError

from cadence.core.auth import (
    REQUIRED_AUTH_COOKIES,
    AuthCredentials,
    _parse_cookie_header,
    build_ytmusicapi_headers,
)
from cadence.core.models import (
    AccountInfo,
    Album,
    Artist,
    LyricLine,
    Lyrics,
    Playlist,
    SearchResults,
    Shelf,
    Track,
)

logger = logging.getLogger(__name__)

_AUTH_STATUS_RE = re.compile(r"\b(401|403)\b")
_AUTH_KEYWORDS = (
    "unauthorized",
    "unauthenticated",
    "forbidden",
    "provide authentication",
    "invalid credentials",
    "auth expired",
    "authentication",
)


class AuthExpiredError(Exception):
    """Raised when YouTube Music credentials are missing, invalid, or expired."""


class NetworkOfflineError(Exception):
    """Raised when a YouTube Music request fails due to network unavailability."""


def _is_auth_error(exc: Exception) -> bool:
    status_code = getattr(exc, "status_code", None)
    if status_code in (401, 403):
        return True
    response = getattr(exc, "response", None)
    if getattr(response, "status_code", None) in (401, 403):
        return True
    if isinstance(exc, (YTMusicError, requests.HTTPError)):
        msg = str(exc).lower()
        if _AUTH_STATUS_RE.search(msg):
            return True
        if any(keyword in msg for keyword in _AUTH_KEYWORDS):
            return True
    return False


def _is_network_error(exc: Exception) -> bool:
    if isinstance(exc, requests.HTTPError):
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        return status is not None and status >= 500
    return isinstance(
        exc,
        (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.RequestException,
            OSError,
            TimeoutError,
            ConnectionError,
        ),
    )


_GOOGLE_THUMB_HOST_RE = re.compile(
    r"^https?://(lh\d+\.googleusercontent\.com|yt\d+\.ggpht\.com|yt\d+\.googleusercontent\.com)/",
    re.IGNORECASE,
)
_GOOGLE_WH_RE = re.compile(r"=w\d+-h\d+([^/?#]*)$")
_GOOGLE_S_RE = re.compile(r"=s\d+([^/?#]*)$")
_YTIMG_LOW_RE = re.compile(
    r"^(https?://i\.ytimg\.com/vi/[^/]+/)(?:default|mqdefault|hqdefault|sddefault)(\.jpg(?:\?.*)?)$",
    re.IGNORECASE,
)


def upgrade_thumbnail_url(
    url: str | None,
    *,
    width: int = 1080,
    height: int = 1080,
) -> str | None:
    """Upgrade low-res Google/YouTube CDN thumbnail URLs to crisp high-resolution variants."""
    if not url:
        return url
    if _GOOGLE_THUMB_HOST_RE.match(url):
        if _GOOGLE_WH_RE.search(url):
            return _GOOGLE_WH_RE.sub(f"=w{width}-h{height}-l90-rj", url)
        if _GOOGLE_S_RE.search(url):
            return _GOOGLE_S_RE.sub(f"=w{width}-h{height}-l90-rj", url)
    m = _YTIMG_LOW_RE.match(url)
    if m:
        return f"{m.group(1)}sddefault{m.group(2)}"
    return url


def _pick_thumbnail(thumbnails: Any, *, prefer_banner: bool = False) -> str | None:
    if not isinstance(thumbnails, list) or not thumbnails:
        return None
    best_url: str | None = None
    best_area = -1
    best_w = 0
    best_h = 0
    for entry in thumbnails:
        if not isinstance(entry, dict):
            continue
        url = entry.get("url")
        if not isinstance(url, str) or not url:
            continue
        width = int(entry.get("width") or 0)
        height = int(entry.get("height") or 0)
        area = width * height
        if area >= best_area:
            best_area = area
            best_url = url
            best_w = width
            best_h = height
    if best_url is None:
        return None
    if prefer_banner and best_w > 0 and best_h > 0 and (best_w / max(1, best_h)) >= 1.35:
        return upgrade_thumbnail_url(best_url, width=1600, height=900)
    return upgrade_thumbnail_url(best_url, width=1080, height=1080)


def _parse_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        cleaned = value.replace(",", "").strip()
        if cleaned.isdigit():
            return int(cleaned)
    return default


def _parse_duration(item: dict[str, Any]) -> int:
    raw_sec = item.get("duration_seconds")
    if isinstance(raw_sec, (int, float)):
        return max(0, int(raw_sec))
    raw_str = item.get("duration") or item.get("length")
    if not isinstance(raw_str, str) or ":" not in raw_str:
        return 0
    parts = raw_str.strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 2:
        return max(0, nums[0] * 60 + nums[1])
    if len(nums) == 3:
        return max(0, nums[0] * 3600 + nums[1] * 60 + nums[2])
    return 0


def _parse_artists_with_ids(raw: Any) -> tuple[list[str], list[str | None]]:
    if not raw:
        return ([], [])
    if isinstance(raw, str):
        cleaned = raw.strip()
        return ([cleaned], [None]) if cleaned else ([], [])
    if isinstance(raw, dict):
        name = raw.get("name")
        if not name:
            return ([], [])
        cid = raw.get("id") or raw.get("browseId") or raw.get("channelId")
        return ([str(name)], [str(cid) if cid else None])
    if isinstance(raw, list):
        names: list[str] = []
        ids: list[str | None] = []
        for entry in raw:
            if isinstance(entry, dict):
                name = entry.get("name")
                if name:
                    names.append(str(name))
                    cid = entry.get("id") or entry.get("browseId") or entry.get("channelId")
                    ids.append(str(cid) if cid else None)
            elif isinstance(entry, str) and entry.strip():
                names.append(entry.strip())
                ids.append(None)
        return (names, ids)
    return ([], [])


def _parse_artists(raw: Any) -> list[str]:
    names, _ids = _parse_artists_with_ids(raw)
    return names


def _parse_album_ref(raw: Any) -> tuple[str | None, str | None]:
    if isinstance(raw, dict):
        name = raw.get("name")
        album_id = raw.get("id")
        return (str(name) if name else None, str(album_id) if album_id else None)
    if isinstance(raw, str) and raw.strip():
        return (raw.strip(), None)
    return (None, None)


def _parse_author(raw: Any) -> str | None:
    if not raw:
        return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    if isinstance(raw, dict):
        name = raw.get("name")
        return str(name) if name else None
    if isinstance(raw, list):
        names = _parse_artists(raw)
        return ", ".join(names) if names else None
    return None


def _normalize_playlist_id(raw_id: Any) -> str:
    pid = str(raw_id or "")
    if pid.startswith("VL") and len(pid) > 2:
        return pid[2:]
    return pid


def _normalize_track(
    item: dict[str, Any],
    *,
    default_album: str | None = None,
    default_album_id: str | None = None,
    default_thumbnail: str | None = None,
    default_liked: bool = False,
) -> Track:
    artists, artist_ids = _parse_artists_with_ids(
        item.get("artists") if item.get("artists") is not None else item.get("artist")
    )
    album_name, album_id = _parse_album_ref(item.get("album"))
    if album_name is None:
        album_name = default_album
    if album_id is None:
        album_id = default_album_id

    thumb = _pick_thumbnail(item.get("thumbnails") or item.get("thumbnail"))
    if thumb is None:
        thumb = default_thumbnail

    like_status = item.get("likeStatus")
    if like_status is not None:
        is_liked = str(like_status).upper() == "LIKE"
    else:
        is_liked = default_liked

    return Track(
        video_id=str(item.get("videoId") or ""),
        title=str(item.get("title") or ""),
        artists=artists,
        artist_ids=artist_ids,
        album=album_name,
        album_id=album_id,
        duration_sec=_parse_duration(item),
        thumbnail_url=thumb,
        is_liked=is_liked,
        set_video_id=str(item["setVideoId"]) if item.get("setVideoId") else None,
    )


def _normalize_album_summary(item: dict[str, Any], *, is_saved: bool = False) -> Album:
    artists, artist_ids = _parse_artists_with_ids(
        item.get("artists") if item.get("artists") is not None else item.get("artist")
    )
    return Album(
        browse_id=str(item.get("browseId") or item.get("id") or ""),
        title=str(item.get("title") or ""),
        artists=artists,
        artist_ids=artist_ids,
        year=str(item["year"]) if item.get("year") is not None else None,
        thumbnail_url=_pick_thumbnail(item.get("thumbnails") or item.get("thumbnail")),
        is_saved=is_saved,
        audio_playlist_id=(
            str(item["audioPlaylistId"]) if item.get("audioPlaylistId") else None
        ),
    )


def _normalize_artist_summary(
    item: dict[str, Any], *, is_subscribed: bool = False
) -> Artist:
    return Artist(
        channel_id=str(
            item.get("browseId") or item.get("channelId") or item.get("id") or ""
        ),
        name=str(item.get("artist") or item.get("name") or item.get("title") or ""),
        thumbnail_url=_pick_thumbnail(item.get("thumbnails") or item.get("thumbnail")),
        subscribers=str(item["subscribers"]) if item.get("subscribers") else None,
        is_subscribed=is_subscribed,
    )


def _normalize_playlist_summary(item: dict[str, Any]) -> Playlist:
    raw_pid = item.get("playlistId") or item.get("id") or item.get("browseId") or ""
    return Playlist(
        playlist_id=_normalize_playlist_id(raw_pid),
        title=str(item.get("title") or ""),
        description=str(item["description"]) if item.get("description") else None,
        author=_parse_author(item.get("author")),
        thumbnail_url=_pick_thumbnail(item.get("thumbnails") or item.get("thumbnail")),
        track_count=_parse_int(
            item.get("trackCount")
            if item.get("trackCount") is not None
            else (item.get("count") if item.get("count") is not None else item.get("itemCount")),
            default=0,
        ),
        is_owned=bool(item.get("owned", False)),
    )


def _normalize_mixed_item(item: dict[str, Any]) -> Track | Album | Playlist | Artist | None:
    if not isinstance(item, dict):
        return None
    if item.get("videoId"):
        return _normalize_track(item)

    browse_id = str(item.get("browseId") or "")
    playlist_id = str(item.get("playlistId") or "")
    result_type = str(item.get("resultType") or "").lower()

    if playlist_id and not browse_id.startswith("MPREb"):
        return _normalize_playlist_summary(item)
    if browse_id:
        if browse_id.startswith("VL") or result_type == "playlist":
            return _normalize_playlist_summary(item)
        if browse_id.startswith("UC") or result_type == "artist" or "subscribers" in item:
            return _normalize_artist_summary(item)
        return _normalize_album_summary(item)
    return None


def _mutation_succeeded(result: Any) -> bool:
    if result is None:
        return True
    if isinstance(result, str):
        upper = result.upper()
        return "FAILED" not in upper and "ERROR" not in upper
    if isinstance(result, dict):
        if "error" in result or "errors" in result:
            return False
        status = result.get("status")
        if isinstance(status, str):
            upper = status.upper()
            return "SUCCEEDED" in upper or ("FAILED" not in upper and "ERROR" not in upper)
        return True
    return bool(result)


class YTMClient:
    """Thread-safe adapter over ytmusicapi.YTMusic producing normalized domain models."""

    def __init__(
        self,
        creds: AuthCredentials | None = None,
        ytmusic_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._factory: Callable[..., Any] = ytmusic_factory or YTMusic
        self._lock = threading.RLock()
        self._api_lock = threading.RLock()
        self._creds: AuthCredentials | None = None
        self._client: Any = None
        self._public_client: Any = None
        self._web_client_context: dict[str, Any] | None = None
        self._mood_params_cache: dict[str, str] | None = None
        self.update_credentials(creds)

    @property
    def is_authenticated(self) -> bool:
        """Return True when valid credentials are currently configured."""
        with self._lock:
            return self._creds is not None

    def update_credentials(self, creds: AuthCredentials | None) -> None:
        """Replace credentials and rebuild the underlying ytmusicapi client."""
        client = self._build_client(creds)
        web_ctx = self._snapshot_web_context(client)
        with self._lock:
            self._creds = creds
            self._client = client
            self._web_client_context = web_ctx

    @staticmethod
    def _snapshot_web_context(client: Any) -> dict[str, Any] | None:
        ctx = getattr(client, "context", None)
        if isinstance(ctx, dict) and isinstance(ctx.get("client"), dict):
            return dict(ctx["client"])
        return None

    def _ensure_web_client_context(self, client: Any) -> None:
        ctx = getattr(client, "context", None)
        if not isinstance(ctx, dict) or not isinstance(ctx.get("client"), dict):
            return
        if ctx["client"].get("clientName") == "ANDROID_MUSIC":
            if self._web_client_context is not None:
                ctx["client"] = dict(self._web_client_context)
            else:
                ctx["client"]["clientName"] = "WEB_REMIX"

    def _get_public_client(self) -> Any:
        with self._lock:
            if self._public_client is None:
                self._public_client = self._factory(None)
            return self._public_client

    def _build_client(self, creds: AuthCredentials | None) -> Any:
        if creds is None:
            return self._factory(None)

        headers = build_ytmusicapi_headers(creds)
        try:
            return self._factory(headers)
        except YTMusicUserError as exc:
            # ytmusicapi hardcodes __Secure-3PAPISID lookup even when SAPISID or
            # __Secure-1PAPISID is present; keep Cookie unmodified after init.
            if "__Secure-3PAPISID" in str(exc) and self._factory is YTMusic:
                cookie_map = _parse_cookie_header(creds.cookie_header)
                sapisid = next(
                    (cookie_map[k] for k in REQUIRED_AUTH_COOKIES if cookie_map.get(k)),
                    "",
                )
                if sapisid:
                    patched = dict(headers)
                    patched["Cookie"] = f"{headers['Cookie']}; __Secure-3PAPISID={sapisid}"
                    client = self._factory(patched)
                    client.base_headers["cookie"] = headers["Cookie"]
                    client.sapisid = sapisid
                    return client
            raise AuthExpiredError("Invalid YouTube Music credentials") from exc

    def _call(
        self,
        op_name: str,
        fn: Callable[[Any], Any],
        *,
        require_auth: bool = False,
        restore_web_context: bool = True,
    ) -> Any:
        with self._lock:
            client = self._client
            is_auth = self._creds is not None

        if require_auth and not is_auth:
            raise AuthExpiredError(f"Authentication required for {op_name}")

        try:
            with self._api_lock:
                if restore_web_context:
                    self._ensure_web_client_context(client)
                try:
                    return fn(client)
                finally:
                    if restore_web_context:
                        self._ensure_web_client_context(client)
        except (AuthExpiredError, NetworkOfflineError):
            raise
        except Exception as exc:
            if _is_auth_error(exc):
                logger.warning("YouTube Music auth error during %s", op_name)
                raise AuthExpiredError(f"Authentication expired during {op_name}") from exc
            if _is_network_error(exc):
                logger.debug(
                    "YouTube Music network error during %s (%s)",
                    op_name,
                    type(exc).__name__,
                )
                raise NetworkOfflineError(
                    f"Network error during {op_name}: {type(exc).__name__}"
                ) from exc
            raise

    # ------------------------------------------------------------------
    # Public / unauthenticated-safe reads
    # ------------------------------------------------------------------

    def get_home(self, limit: int = 6) -> list[Shelf]:
        """Fetch personalized or public Home shelves."""
        raw_shelves = self._call("get_home", lambda c: c.get_home(limit=limit))
        shelves: list[Shelf] = []
        for raw in raw_shelves or []:
            if not isinstance(raw, dict):
                continue
            items: list[Track | Album | Playlist | Artist] = []
            for entry in raw.get("contents") or []:
                normalized = _normalize_mixed_item(entry)
                if normalized is not None:
                    items.append(normalized)
            if items or raw.get("title"):
                shelves.append(Shelf(title=str(raw.get("title") or ""), items=items))
        return shelves

    def _get_mood_params_map(self) -> dict[str, str]:
        """Fetch and cache YouTube Music mood category title -> params mapping."""
        with self._lock:
            if self._mood_params_cache is not None:
                return dict(self._mood_params_cache)
        mapping: dict[str, str] = {}
        try:
            raw = self._call("get_mood_categories", lambda c: c.get_mood_categories()) or {}
            if isinstance(raw, dict):
                for entries in raw.values():
                    if not isinstance(entries, list):
                        continue
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        title = str(entry.get("title") or "").strip().lower()
                        params = str(entry.get("params") or "").strip()
                        if title and params:
                            mapping[title] = params
        except (AuthExpiredError, NetworkOfflineError):
            raise
        except Exception as exc:
            logger.debug("Mood categories lookup unavailable (%s); using search fallback", exc)
        with self._lock:
            self._mood_params_cache = mapping
        return dict(mapping)

    def get_mood_feed(self, mood: str) -> list[Shelf]:
        """Fetch curated YouTube Music playlists and quick-play tracks for a mood chip."""
        clean = mood.strip()
        if not clean:
            return self.get_home(limit=8)

        mood_lower = clean.lower()
        synonyms: dict[str, tuple[str, ...]] = {
            "energize": ("energize", "energy", "feel good", "party"),
            "focus": ("focus", "study", "concentration"),
            "relax": ("relax", "chill", "sleep", "calm"),
            "workout": ("workout", "fitness", "gym"),
            "commute": ("commute", "drive", "travel"),
        }
        keywords = synonyms.get(mood_lower, (mood_lower,))

        playlists: list[Playlist] = []
        try:
            params_map = self._get_mood_params_map()
            matched_params: str | None = None
            for kw in keywords:
                if kw in params_map:
                    matched_params = params_map[kw]
                    break
            if matched_params is None:
                for title_key, params_val in params_map.items():
                    if any(kw in title_key for kw in keywords):
                        matched_params = params_val
                        break
            if matched_params:
                raw_pls = (
                    self._call(
                        "get_mood_playlists",
                        lambda c, p=matched_params: c.get_mood_playlists(p),
                    )
                    or []
                )
                playlists = [
                    _normalize_playlist_summary(p)
                    for p in raw_pls
                    if isinstance(p, dict) and (p.get("playlistId") or p.get("browseId"))
                ]
        except (AuthExpiredError, NetworkOfflineError):
            raise
        except Exception as exc:
            logger.debug("Mood playlists fetch failed for %r (%s); falling back", clean, exc)

        # Fetch quick-play mix tracks + fallback playlists if mood categories returned none
        songs: list[Track] = []
        try:
            song_res = self.search(f"{clean} music mix", filter_type="songs")
            songs = song_res.songs[:9]
        except (AuthExpiredError, NetworkOfflineError):
            raise
        except Exception as exc:
            logger.debug("Mood songs lookup failed for %r: %s", clean, exc)

        if not playlists:
            try:
                pl_res = self.search(f"{clean} mix playlist", filter_type="playlists")
                playlists = pl_res.playlists[:12]
            except (AuthExpiredError, NetworkOfflineError):
                raise
            except Exception as exc:
                logger.debug("Mood playlists fallback failed for %r: %s", clean, exc)

        shelves: list[Shelf] = []
        if songs:
            shelves.append(Shelf(title=f"Quick picks • {clean}", items=list(songs)))
        if playlists:
            shelves.append(Shelf(title=f"{clean} Mixes & Playlists", items=list(playlists)))
        return shelves

    def get_explore(self) -> list[Shelf]:
        """Fetch Explore sections normalized as Shelf objects."""
        raw = self._call("get_explore", lambda c: c.get_explore()) or {}
        shelves: list[Shelf] = []

        new_releases = raw.get("new_releases") or []
        album_items = [_normalize_album_summary(a) for a in new_releases if isinstance(a, dict)]
        if album_items:
            shelves.append(Shelf(title="New Releases", items=list(album_items)))

        top_songs = (raw.get("top_songs") or {}).get("items") or []
        top_items = [
            _normalize_track(t)
            for t in top_songs
            if isinstance(t, dict) and t.get("videoId")
        ]
        if top_items:
            shelves.append(Shelf(title="Top Songs", items=list(top_items)))

        trending = (raw.get("trending") or {}).get("items") or []
        trending_items = [
            _normalize_track(t)
            for t in trending
            if isinstance(t, dict) and t.get("videoId")
        ]
        if trending_items:
            shelves.append(Shelf(title="Trending", items=list(trending_items)))

        new_videos = raw.get("new_videos") or []
        video_items = [
            _normalize_track(t)
            for t in new_videos
            if isinstance(t, dict) and t.get("videoId")
        ]
        if video_items:
            shelves.append(Shelf(title="New Music Videos", items=list(video_items)))

        return shelves

    def search(self, query: str, filter_type: str | None = None) -> SearchResults:
        """Search the YouTube Music catalog."""
        try:
            raw_results = self._call(
                "search", lambda c: c.search(query, filter=filter_type)
            )
        except YTMusicServerError as exc:
            if not self.is_authenticated:
                raise
            logger.warning(
                "Authenticated search failed (%s); falling back to public catalog search",
                exc,
            )
            pub_client = self._get_public_client()
            try:
                with self._api_lock:
                    self._ensure_web_client_context(pub_client)
                    raw_results = pub_client.search(query, filter=filter_type)
            except Exception as pub_exc:
                if _is_network_error(pub_exc):
                    raise NetworkOfflineError(
                        f"Network error during search: {type(pub_exc).__name__}"
                    ) from pub_exc
                raise
        results = SearchResults()
        fallback = (filter_type or "").lower()

        for item in raw_results or []:
            if not isinstance(item, dict):
                continue
            rtype = str(item.get("resultType") or "").lower()

            if rtype in ("song", "video") or (not rtype and fallback in ("songs", "videos")):
                if item.get("videoId"):
                    results.songs.append(_normalize_track(item))
            elif rtype == "album" or (not rtype and fallback == "albums"):
                results.albums.append(_normalize_album_summary(item))
            elif rtype == "artist" or (not rtype and fallback == "artists"):
                results.artists.append(_normalize_artist_summary(item))
            elif rtype == "playlist" or (
                not rtype
                and fallback in ("playlists", "community_playlists", "featured_playlists")
            ):
                results.playlists.append(_normalize_playlist_summary(item))
            else:
                mixed = _normalize_mixed_item(item)
                if isinstance(mixed, Track):
                    results.songs.append(mixed)
                elif isinstance(mixed, Album):
                    results.albums.append(mixed)
                elif isinstance(mixed, Artist):
                    results.artists.append(mixed)
                elif isinstance(mixed, Playlist):
                    results.playlists.append(mixed)
        return results

    def get_album(self, browse_id: str) -> Album:
        """Fetch full album details and tracklist."""
        raw = self._call("get_album", lambda c: c.get_album(browse_id)) or {}
        title = str(raw.get("title") or "")
        thumb = _pick_thumbnail(raw.get("thumbnails"))
        artists, artist_ids = _parse_artists_with_ids(raw.get("artists") or raw.get("artist"))
        tracks = [
            _normalize_track(
                t,
                default_album=title or None,
                default_album_id=browse_id,
                default_thumbnail=thumb,
            )
            for t in (raw.get("tracks") or [])
            if isinstance(t, dict) and t.get("videoId")
        ]
        # Fill missing track artist_ids from album artist_ids when single-artist match
        for tr in tracks:
            if not tr.artists and artists:
                tr.artists = list(artists)
                tr.artist_ids = list(artist_ids)
            elif len(tr.artists) == len(artists) and all(cid is None for cid in tr.artist_ids):
                if [a.lower() for a in tr.artists] == [a.lower() for a in artists]:
                    tr.artist_ids = list(artist_ids)

        is_saved = bool(raw.get("inLibrary", False)) or (
            str(raw.get("likeStatus") or "").upper() == "LIKE"
        )
        return Album(
            browse_id=browse_id,
            title=title,
            artists=artists,
            artist_ids=artist_ids,
            year=str(raw["year"]) if raw.get("year") is not None else None,
            thumbnail_url=thumb,
            tracks=tracks,
            is_saved=is_saved,
            audio_playlist_id=(
                str(raw["audioPlaylistId"]) if raw.get("audioPlaylistId") else None
            ),
            description=str(raw["description"]) if raw.get("description") else None,
            duration_text=str(raw["duration"]) if raw.get("duration") else None,
        )

    def get_artist(self, channel_id: str) -> Artist:
        """Fetch artist details, top songs, albums, singles, and related artists."""
        raw = self._call("get_artist", lambda c: c.get_artist(channel_id)) or {}
        resolved_cid = str(raw.get("channelId") or channel_id)
        artist_name = str(raw.get("name") or raw.get("artist") or "")

        songs_block = raw.get("songs") or {}
        top_songs = [
            _normalize_track(t)
            for t in (songs_block.get("results") or [])
            if isinstance(t, dict) and t.get("videoId")
        ]
        for tr in top_songs:
            if artist_name and not tr.artists:
                tr.artists = [artist_name]
                tr.artist_ids = [resolved_cid]

        studio_albums: list[Album] = []
        singles: list[Album] = []
        for section_key, bucket in (("albums", studio_albums), ("singles", singles)):
            section = raw.get(section_key) or {}
            for entry in section.get("results") or []:
                if not isinstance(entry, dict):
                    continue
                album = _normalize_album_summary(entry)
                if not album.artists and artist_name:
                    album.artists = [artist_name]
                    album.artist_ids = [resolved_cid]
                bucket.append(album)

        related_artists: list[Artist] = []
        related_section = raw.get("related") or {}
        for entry in related_section.get("results") or []:
            if not isinstance(entry, dict):
                continue
            rel = _normalize_artist_summary(entry)
            if rel.channel_id and rel.name:
                related_artists.append(rel)

        return Artist(
            channel_id=resolved_cid,
            name=artist_name,
            thumbnail_url=_pick_thumbnail(raw.get("thumbnails"), prefer_banner=False),
            subscribers=str(raw["subscribers"]) if raw.get("subscribers") else None,
            monthly_audience=(
                str(raw["monthlyListeners"])
                if raw.get("monthlyListeners")
                else (str(raw["views"]) if raw.get("views") else None)
            ),
            description=str(raw["description"]) if raw.get("description") else None,
            top_songs=top_songs,
            albums=[*studio_albums, *singles],
            studio_albums=studio_albums,
            singles=singles,
            related_artists=related_artists,
            is_subscribed=bool(raw.get("subscribed", False)),
        )

    def get_playlist(self, playlist_id: str, limit: int | None = 100) -> Playlist:
        """Fetch playlist metadata and tracks."""
        raw = (
            self._call(
                "get_playlist",
                lambda c: c.get_playlist(playlist_id, limit=limit),
            )
            or {}
        )
        tracks = [
            _normalize_track(t)
            for t in (raw.get("tracks") or [])
            if isinstance(t, dict) and t.get("videoId")
        ]
        pid = _normalize_playlist_id(raw.get("id") or playlist_id)
        return Playlist(
            playlist_id=pid,
            title=str(raw.get("title") or ""),
            description=str(raw["description"]) if raw.get("description") else None,
            author=_parse_author(raw.get("author")),
            thumbnail_url=_pick_thumbnail(raw.get("thumbnails")),
            track_count=_parse_int(raw.get("trackCount"), default=len(tracks)),
            tracks=tracks,
            is_owned=bool(raw.get("owned", False)),
        )

    def get_watch_playlist(self, video_id: str, limit: int = 25) -> list[Track]:
        """Fetch Up Next / radio tracks seeded by a video ID."""
        raw = (
            self._call(
                "get_watch_playlist",
                lambda c: c.get_watch_playlist(videoId=video_id, limit=limit),
            )
            or {}
        )
        return [
            _normalize_track(t)
            for t in (raw.get("tracks") or [])
            if isinstance(t, dict) and t.get("videoId")
        ]

    @staticmethod
    def _parse_lyrics_response(raw: Any) -> Lyrics | None:
        if not raw or not isinstance(raw, dict):
            return None

        if raw.get("hasTimestamps") and isinstance(raw.get("lyrics"), list):
            synced: list[LyricLine] = []
            for item in raw["lyrics"]:
                if hasattr(item, "start_time") and hasattr(item, "text"):
                    synced.append(
                        LyricLine(
                            time_sec=float(item.start_time) / 1000.0,
                            text=str(item.text),
                        )
                    )
                elif isinstance(item, dict):
                    start_ms = item.get("start_time") or item.get("startTimeMilliseconds") or 0
                    synced.append(
                        LyricLine(
                            time_sec=float(start_ms) / 1000.0,
                            text=str(item.get("text") or item.get("lyricLine") or ""),
                        )
                    )
            if synced:
                plain = "\n".join(line.text for line in synced)
                return Lyrics(synced_lines=synced, plain_text=plain, source="ytm")

        text = raw.get("lyrics")
        if isinstance(text, str) and text:
            return Lyrics(synced_lines=[], plain_text=text, source="ytm")
        return None

    def get_lyrics(self, video_id: str) -> Lyrics | None:
        """Fetch lyrics for a video ID via watch playlist browse ID."""
        watch = (
            self._call(
                "get_watch_playlist",
                lambda c: c.get_watch_playlist(videoId=video_id),
            )
            or {}
        )
        browse_id = watch.get("lyrics")
        if not browse_id:
            return None

        parsed: Lyrics | None = None
        try:
            raw = self._call(
                "get_lyrics",
                lambda c: c.get_lyrics(browse_id, timestamps=True),
            )
            parsed = self._parse_lyrics_response(raw)
        except (AuthExpiredError, NetworkOfflineError):
            raise
        except Exception as exc:
            logger.debug(
                "Timestamped YTM lyrics failed for %s (%s); trying public/plain fallback",
                video_id,
                exc,
            )

        if parsed is not None and parsed.is_synced:
            return parsed

        # When signed in with browser cookies, ANDROID_MUSIC timestamps=True can fail or return plain;
        # try an unauthenticated public client with timestamps=True to recover clickable synced lyrics.
        if self.is_authenticated:
            pub_client = self._get_public_client()
            try:
                with self._api_lock:
                    self._ensure_web_client_context(pub_client)
                    try:
                        raw_pub = pub_client.get_lyrics(browse_id, timestamps=True)
                    finally:
                        self._ensure_web_client_context(pub_client)
                pub_parsed = self._parse_lyrics_response(raw_pub)
                if pub_parsed is not None and pub_parsed.is_synced:
                    return pub_parsed
                if parsed is None and pub_parsed is not None:
                    parsed = pub_parsed
            except Exception as pub_exc:
                logger.debug(
                    "Public timestamped YTM lyrics fallback failed for %s: %s",
                    video_id,
                    pub_exc,
                )

        if parsed is not None:
            return parsed

        raw_plain = self._call(
            "get_lyrics_plain",
            lambda c: c.get_lyrics(browse_id, timestamps=False),
        )
        return self._parse_lyrics_response(raw_plain)

    # ------------------------------------------------------------------
    # Authenticated reads
    # ------------------------------------------------------------------

    def get_liked_songs(self, limit: int = 100) -> Playlist:
        """Fetch the authenticated user's Liked Songs playlist."""
        raw = (
            self._call(
                "get_liked_songs",
                lambda c: c.get_liked_songs(limit=limit),
                require_auth=True,
            )
            or {}
        )
        tracks = [
            _normalize_track(t, default_liked=True)
            for t in (raw.get("tracks") or [])
            if isinstance(t, dict) and t.get("videoId")
        ]
        return Playlist(
            playlist_id=str(raw.get("id") or "LM"),
            title=str(raw.get("title") or "Liked Music"),
            description=str(raw["description"]) if raw.get("description") else None,
            author=_parse_author(raw.get("author")),
            thumbnail_url=_pick_thumbnail(raw.get("thumbnails")),
            track_count=_parse_int(raw.get("trackCount"), default=len(tracks)),
            tracks=tracks,
            is_owned=True,
        )

    def get_library_playlists(self, limit: int = 50) -> list[Playlist]:
        """Fetch playlists saved in the user's library."""
        raw = (
            self._call(
                "get_library_playlists",
                lambda c: c.get_library_playlists(limit=limit),
                require_auth=True,
            )
            or []
        )
        return [_normalize_playlist_summary(p) for p in raw if isinstance(p, dict)]

    def get_library_albums(self, limit: int = 50) -> list[Album]:
        """Fetch albums saved in the user's library."""
        raw = (
            self._call(
                "get_library_albums",
                lambda c: c.get_library_albums(limit=limit),
                require_auth=True,
            )
            or []
        )
        return [
            _normalize_album_summary(a, is_saved=True)
            for a in raw
            if isinstance(a, dict)
        ]

    def get_library_artists(self, limit: int = 50) -> list[Artist]:
        """Fetch artists in the user's library."""
        raw = (
            self._call(
                "get_library_artists",
                lambda c: c.get_library_artists(limit=limit),
                require_auth=True,
            )
            or []
        )
        return [
            _normalize_artist_summary(a, is_subscribed=True)
            for a in raw
            if isinstance(a, dict)
        ]

    def get_history(self) -> list[Track]:
        """Fetch the authenticated user's playback history."""
        raw = (
            self._call(
                "get_history",
                lambda c: c.get_history(),
                require_auth=True,
            )
            or []
        )
        return [
            _normalize_track(t)
            for t in raw
            if isinstance(t, dict) and t.get("videoId")
        ]

    def get_account_info(self) -> AccountInfo | None:
        """Fetch the authenticated user's account name, handle, and avatar URL."""
        raw = self._call(
            "get_account_info",
            lambda c: c.get_account_info(),
            require_auth=True,
        )
        if not isinstance(raw, dict):
            return None
        name = str(raw.get("accountName") or "").strip()
        if not name:
            return None
        raw_handle = raw.get("channelHandle")
        handle = str(raw_handle).strip() if raw_handle else None
        raw_photo = raw.get("accountPhotoUrl")
        avatar_url = str(raw_photo).strip() if raw_photo else None
        return AccountInfo(
            account_name=name,
            channel_handle=handle or None,
            avatar_url=avatar_url or None,
        )

    # ------------------------------------------------------------------
    # Authenticated mutations & history sync
    # ------------------------------------------------------------------

    def rate_song(self, video_id: str, rating: str) -> bool:
        """Rate a song ('LIKE', 'DISLIKE', or 'INDIFFERENT')."""
        res = self._call(
            "rate_song",
            lambda c: c.rate_song(video_id, rating),
            require_auth=True,
        )
        return _mutation_succeeded(res)

    def create_playlist(
        self,
        title: str,
        description: str = "",
        privacy_status: str = "PRIVATE",
    ) -> str:
        """Create a new playlist and return its playlist ID."""
        res = self._call(
            "create_playlist",
            lambda c: c.create_playlist(
                title, description, privacy_status=privacy_status
            ),
            require_auth=True,
        )
        if isinstance(res, str):
            return res
        if isinstance(res, dict) and res.get("playlistId"):
            return str(res["playlistId"])
        raise RuntimeError("Failed to create YouTube Music playlist")

    def edit_playlist(
        self,
        playlist_id: str,
        title: str | None = None,
        description: str | None = None,
    ) -> bool:
        """Edit an existing playlist's title or description."""
        res = self._call(
            "edit_playlist",
            lambda c: c.edit_playlist(playlist_id, title=title, description=description),
            require_auth=True,
        )
        return _mutation_succeeded(res)

    def delete_playlist(self, playlist_id: str) -> bool:
        """Delete an owned playlist."""
        res = self._call(
            "delete_playlist",
            lambda c: c.delete_playlist(playlist_id),
            require_auth=True,
        )
        return _mutation_succeeded(res)

    def add_playlist_items(self, playlist_id: str, video_ids: list[str]) -> bool:
        """Add tracks by video ID to a playlist."""
        if not video_ids:
            if not self.is_authenticated:
                raise AuthExpiredError("Authentication required for add_playlist_items")
            return True
        res = self._call(
            "add_playlist_items",
            lambda c: c.add_playlist_items(playlist_id, videoIds=video_ids),
            require_auth=True,
        )
        return _mutation_succeeded(res)

    def remove_playlist_items(
        self, playlist_id: str, items: list[dict[str, str]]
    ) -> bool:
        """Remove tracks (with videoId and setVideoId) from a playlist."""
        if not items:
            if not self.is_authenticated:
                raise AuthExpiredError(
                    "Authentication required for remove_playlist_items"
                )
            return True
        res = self._call(
            "remove_playlist_items",
            lambda c: c.remove_playlist_items(playlist_id, videos=items),
            require_auth=True,
        )
        return _mutation_succeeded(res)

    def subscribe_artist(self, channel_id: str, subscribe: bool = True) -> bool:
        """Subscribe or unsubscribe from an artist channel."""
        if subscribe:
            res = self._call(
                "subscribe_artist",
                lambda c: c.subscribe_artist(channel_id),
                require_auth=True,
            )
        else:
            res = self._call(
                "unsubscribe_artists",
                lambda c: c.unsubscribe_artists([channel_id]),
                require_auth=True,
            )
        return _mutation_succeeded(res)

    def rate_playlist(self, playlist_id: str, rating: str) -> bool:
        """Save ('LIKE') or remove ('INDIFFERENT') a playlist/album in library."""
        res = self._call(
            "rate_playlist",
            lambda c: c.rate_playlist(playlist_id, rating),
            require_auth=True,
        )
        return _mutation_succeeded(res)

    def report_playback(self, video_id: str) -> bool:
        """Report playback to YouTube Music history; returns False if offline/unauth."""
        if not self.is_authenticated:
            return False

        try:
            song = self._call(
                "get_song",
                lambda c: c.get_song(video_id),
                require_auth=True,
            )
            if not isinstance(song, dict):
                return False
            resp = self._call(
                "add_history_item",
                lambda c: c.add_history_item(song),
                require_auth=True,
            )
        except NetworkOfflineError:
            return False

        status = getattr(resp, "status_code", None)
        if status in (401, 403):
            logger.warning("YouTube Music auth error during report_playback")
            raise AuthExpiredError("Authentication expired during report_playback")
        if status is not None:
            return 200 <= int(status) < 300
        return resp is not None
