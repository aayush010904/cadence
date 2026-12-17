"""Unit tests for cadence.core.ytm_client."""

from __future__ import annotations

import ast
from io import StringIO
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from ytmusicapi.exceptions import YTMusicServerError, YTMusicUserError
from ytmusicapi.models.lyrics import LyricLine as YTMusicLyricLine

from cadence.core.auth import AuthCredentials, parse_raw_headers
from cadence.core.logging_utils import SecretRedactingFilter
from cadence.core.models import Album, Artist, Playlist, SearchResults, Shelf, Track
from cadence.core.ytm_client import AuthExpiredError, NetworkOfflineError, YTMClient


class FakeYTMusic:
    """Configurable fake YTMusic backend for unit testing."""

    def __init__(self, auth: Any = None) -> None:
        self.auth = auth
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.responses: dict[str, Any] = {}
        self.errors: dict[str, Exception] = {}

    def _dispatch(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((name, args, kwargs))
        if name in self.errors:
            raise self.errors[name]
        val = self.responses.get(name)
        if callable(val):
            return val(*args, **kwargs)
        return val

    def get_home(self, limit: int = 3) -> Any:
        return self._dispatch("get_home", limit=limit)

    def get_explore(self) -> Any:
        return self._dispatch("get_explore")

    def search(self, query: str, filter: str | None = None, **kwargs: Any) -> Any:
        return self._dispatch("search", query, filter=filter, **kwargs)

    def get_album(self, browseId: str) -> Any:
        return self._dispatch("get_album", browseId)

    def get_artist(self, channelId: str) -> Any:
        return self._dispatch("get_artist", channelId)

    def get_playlist(self, playlistId: str, limit: int | None = 100, **kwargs: Any) -> Any:
        return self._dispatch("get_playlist", playlistId, limit=limit, **kwargs)

    def get_watch_playlist(
        self,
        videoId: str | None = None,
        playlistId: str | None = None,
        limit: int = 25,
        **kwargs: Any,
    ) -> Any:
        return self._dispatch(
            "get_watch_playlist",
            videoId=videoId,
            playlistId=playlistId,
            limit=limit,
            **kwargs,
        )

    def get_lyrics(self, browseId: str, timestamps: bool | None = False) -> Any:
        return self._dispatch("get_lyrics", browseId, timestamps=timestamps)

    def get_liked_songs(self, limit: int = 100) -> Any:
        return self._dispatch("get_liked_songs", limit=limit)

    def get_library_playlists(self, limit: int | None = 25) -> Any:
        return self._dispatch("get_library_playlists", limit=limit)

    def get_account_info(self) -> Any:
        return self._dispatch("get_account_info")

    def get_library_albums(self, limit: int = 25, **kwargs: Any) -> Any:
        return self._dispatch("get_library_albums", limit=limit, **kwargs)

    def get_library_artists(self, limit: int = 25, **kwargs: Any) -> Any:
        return self._dispatch("get_library_artists", limit=limit, **kwargs)

    def get_history(self) -> Any:
        return self._dispatch("get_history")

    def rate_song(self, videoId: str, rating: str = "INDIFFERENT") -> Any:
        return self._dispatch("rate_song", videoId, rating)

    def create_playlist(
        self,
        title: str,
        description: str,
        privacy_status: str = "PRIVATE",
        **kwargs: Any,
    ) -> Any:
        return self._dispatch(
            "create_playlist",
            title,
            description,
            privacy_status=privacy_status,
            **kwargs,
        )

    def edit_playlist(
        self,
        playlistId: str,
        title: str | None = None,
        description: str | None = None,
        **kwargs: Any,
    ) -> Any:
        return self._dispatch(
            "edit_playlist",
            playlistId,
            title=title,
            description=description,
            **kwargs,
        )

    def delete_playlist(self, playlistId: str) -> Any:
        return self._dispatch("delete_playlist", playlistId)

    def add_playlist_items(
        self,
        playlistId: str,
        videoIds: list[str] | None = None,
        **kwargs: Any,
    ) -> Any:
        return self._dispatch("add_playlist_items", playlistId, videoIds=videoIds, **kwargs)

    def remove_playlist_items(
        self,
        playlistId: str,
        videos: list[dict[str, Any]],
    ) -> Any:
        return self._dispatch("remove_playlist_items", playlistId, videos=videos)

    def subscribe_artist(self, channelId: str) -> Any:
        return self._dispatch("subscribe_artist", channelId)

    def unsubscribe_artists(self, channelIds: list[str]) -> Any:
        return self._dispatch("unsubscribe_artists", channelIds)

    def rate_playlist(self, playlistId: str, rating: str = "INDIFFERENT") -> Any:
        return self._dispatch("rate_playlist", playlistId, rating)

    def get_song(self, videoId: str, **kwargs: Any) -> Any:
        return self._dispatch("get_song", videoId, **kwargs)

    def add_history_item(self, song: dict[str, Any]) -> Any:
        return self._dispatch("add_history_item", song)


def _sample_creds() -> AuthCredentials:
    return parse_raw_headers(
        "Cookie: SAPISID=secret_sapisid_987654; __Secure-3PAPISID=secret_3p_987654; SID=secret_sid_abcdef"
    )


def test_ytm_client_has_zero_gtk_imports() -> None:
    src_path = Path(__file__).resolve().parent.parent / "cadence" / "core" / "ytm_client.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    forbidden = {"Gtk", "Adw", "Gdk", "Gsk", "Pango", "Graphene", "gi"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in forbidden
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".")[0]
            assert mod not in forbidden
            if node.module == "gi.repository":
                for alias in node.names:
                    assert alias.name not in forbidden


def test_credentials_lifecycle_and_factory_headers() -> None:
    created: list[FakeYTMusic] = []

    def factory(auth: Any = None) -> FakeYTMusic:
        inst = FakeYTMusic(auth)
        created.append(inst)
        return inst

    client = YTMClient(creds=None, ytmusic_factory=factory)
    assert client.is_authenticated is False
    assert len(created) == 1
    assert created[0].auth is None

    creds = _sample_creds()
    client.update_credentials(creds)
    assert client.is_authenticated is True
    assert len(created) == 2
    headers = created[1].auth
    assert isinstance(headers, dict)
    assert headers["Authorization"].startswith("SAPISIDHASH ")
    assert headers["X-Goog-AuthUser"] == "0"
    assert "SAPISID=secret_sapisid_987654" in headers["Cookie"]

    client.update_credentials(None)
    assert client.is_authenticated is False
    assert len(created) == 3
    assert created[2].auth is None


def test_real_ytmusic_factory_handles_sapisid_without_3papisid() -> None:
    creds = parse_raw_headers("Cookie: SAPISID=only_sapisid_secret_123")
    client = YTMClient(creds=creds)
    assert client.is_authenticated is True
    assert client._client.sapisid == "only_sapisid_secret_123"
    assert "__Secure-3PAPISID" not in client._client.base_headers["cookie"]


def test_get_home_and_get_explore_normalization() -> None:
    fake = FakeYTMusic()
    fake.responses["get_home"] = [
        {
            "title": "Quick picks",
            "contents": [
                {
                    "title": "Midnight City",
                    "videoId": "vid_home_1",
                    "artists": [{"name": "M83", "id": "UC1"}],
                    "album": {"name": "Hurry Up", "id": "MPREb_1"},
                    "duration": "4:03",
                    "thumbnails": [
                        {"url": "https://img/small.jpg", "width": 60, "height": 60},
                        {"url": "https://img/large.jpg", "width": 544, "height": 544},
                    ],
                },
                {
                    "title": "Discovery Album",
                    "browseId": "MPREb_alb1",
                    "artists": [{"name": "Artist X", "id": "UC2"}],
                    "year": "2024",
                    "thumbnails": [{"url": "https://img/alb.jpg", "width": 226, "height": 226}],
                },
                {
                    "title": "Synthwave Mix",
                    "playlistId": "PLmix123",
                    "author": [{"name": "YTM", "id": "UC3"}],
                    "count": "42",
                    "thumbnails": [{"url": "https://img/pl.jpg", "width": 226, "height": 226}],
                },
                {
                    "title": "Some Artist",
                    "browseId": "UCartist99",
                    "subscribers": "1.2M",
                    "thumbnails": [{"url": "https://img/art.jpg", "width": 226, "height": 226}],
                },
            ],
        }
    ]
    fake.responses["get_explore"] = {
        "new_releases": [
            {
                "title": "Fresh LP",
                "browseId": "MPREb_fresh",
                "artists": [{"name": "New Band", "id": "UC4"}],
                "year": "2026",
                "thumbnails": [{"url": "https://img/fresh.jpg", "width": 544, "height": 544}],
            }
        ],
        "top_songs": {
            "playlist": "VLPLtop",
            "items": [
                {
                    "title": "Chart Hit",
                    "videoId": "vid_top_1",
                    "artists": [{"name": "Star", "id": "UC5"}],
                    "thumbnails": [{"url": "https://img/top.jpg", "width": 120, "height": 120}],
                }
            ],
        },
        "trending": {
            "playlist": "VLOLAtrend",
            "items": [
                {
                    "title": "Viral Track",
                    "videoId": "vid_trend_1",
                    "artists": [{"name": "Creator", "id": "UC6"}],
                }
            ],
        },
        "moods_and_genres": [{"title": "Chill", "params": "ggMPOg1u"}],
    }

    client = YTMClient(ytmusic_factory=lambda _auth=None: fake)
    home = client.get_home(limit=6)
    assert len(home) == 1
    assert isinstance(home[0], Shelf)
    assert home[0].title == "Quick picks"
    assert len(home[0].items) == 4
    assert isinstance(home[0].items[0], Track)
    assert home[0].items[0].duration_sec == 243
    assert home[0].items[0].thumbnail_url == "https://img/large.jpg"
    assert home[0].items[0].album_id == "MPREb_1"
    assert isinstance(home[0].items[1], Album)
    assert home[0].items[1].browse_id == "MPREb_alb1"
    assert isinstance(home[0].items[2], Playlist)
    assert home[0].items[2].playlist_id == "PLmix123"
    assert home[0].items[2].track_count == 42
    assert isinstance(home[0].items[3], Artist)
    assert home[0].items[3].channel_id == "UCartist99"

    explore = client.get_explore()
    assert [s.title for s in explore] == ["New Releases", "Top Songs", "Trending"]
    assert isinstance(explore[0].items[0], Album)
    assert isinstance(explore[1].items[0], Track)
    assert isinstance(explore[2].items[0], Track)


def test_search_normalization() -> None:
    fake = FakeYTMusic()
    fake.responses["search"] = [
        {
            "resultType": "song",
            "videoId": "s1",
            "title": "Wonderwall",
            "artists": [{"name": "Oasis", "id": "UC1"}],
            "album": {"name": "Morning Glory", "id": "MPREb_mg"},
            "duration_seconds": 259,
            "thumbnails": [{"url": "https://img/s1.jpg", "width": 120, "height": 120}],
        },
        {
            "resultType": "video",
            "videoId": "v1",
            "title": "Wonderwall (Live)",
            "artists": [{"name": "Oasis", "id": "UC1"}],
            "duration": "4:38",
        },
        {
            "resultType": "album",
            "browseId": "MPREb_mg",
            "title": "Morning Glory",
            "artist": "Oasis",
            "year": "1995",
        },
        {
            "resultType": "artist",
            "browseId": "UC1",
            "artist": "Oasis",
        },
        {
            "resultType": "playlist",
            "browseId": "VLPL999",
            "title": "90s Britpop",
            "author": "Curator",
            "itemCount": "50",
        },
    ]

    client = YTMClient(ytmusic_factory=lambda _auth=None: fake)
    res = client.search("oasis", filter_type="songs")
    assert isinstance(res, SearchResults)
    assert [t.video_id for t in res.songs] == ["s1", "v1"]
    assert res.songs[0].duration_sec == 259
    assert res.songs[1].duration_sec == 278
    assert len(res.albums) == 1
    assert res.albums[0].artists == ["Oasis"]
    assert len(res.artists) == 1
    assert res.artists[0].channel_id == "UC1"
    assert res.artists[0].name == "Oasis"
    assert len(res.playlists) == 1
    assert res.playlists[0].playlist_id == "PL999"
    assert res.playlists[0].track_count == 50


def test_album_artist_playlist_watch_and_lyrics() -> None:
    fake = FakeYTMusic()
    fake.responses["get_album"] = {
        "title": "Revival",
        "artists": [{"name": "Eminem", "id": "UCem"}],
        "year": "2017",
        "thumbnails": [{"url": "https://img/revival.jpg", "width": 544, "height": 544}],
        "likeStatus": "LIKE",
        "tracks": [
            {
                "videoId": "tr1",
                "title": "Walk On Water",
                "artists": [{"name": "Eminem"}],
                "album": "Revival",
                "duration_seconds": 303,
                "thumbnails": None,
                "likeStatus": "INDIFFERENT",
            }
        ],
    }
    fake.responses["get_artist"] = {
        "name": "Oasis",
        "channelId": "UCoasis_sub",
        "subscribers": "3.86M",
        "description": "Rock band",
        "subscribed": True,
        "thumbnails": [{"url": "https://img/oasis.jpg", "width": 544, "height": 544}],
        "songs": {
            "results": [
                {
                    "videoId": "w1",
                    "title": "Wonderwall",
                    "artist": "Oasis",
                    "album": "Morning Glory",
                }
            ]
        },
        "albums": {
            "results": [
                {"browseId": "MPREb_a1", "title": "Definitely Maybe", "year": "1994"}
            ]
        },
        "singles": {
            "results": [
                {"browseId": "MPREb_s1", "title": "Stand By Me", "year": "1997"}
            ]
        },
    }
    fake.responses["get_playlist"] = {
        "id": "PL123",
        "title": "Roadtrip",
        "description": "Long drive",
        "author": {"name": "Alice", "id": "UCalice"},
        "trackCount": 1,
        "owned": True,
        "thumbnails": [{"url": "https://img/pl123.jpg", "width": 300, "height": 300}],
        "tracks": [
            {
                "videoId": "p1",
                "title": "Highway",
                "artists": [{"name": "Driver"}],
                "duration": "3:20",
                "likeStatus": "LIKE",
                "setVideoId": "SET_1",
            }
        ],
    }
    fake.responses["get_watch_playlist"] = {
        "tracks": [
            {"videoId": "w_next_1", "title": "Up Next", "length": "2:30", "artists": [{"name": "DJ"}]}
        ],
        "lyrics": "MPLYt_123",
    }
    fake.responses["get_lyrics"] = {
        "hasTimestamps": True,
        "source": "LyricFind",
        "lyrics": [
            YTMusicLyricLine(text="Line one", start_time=1500, end_time=3000, id=1),
            YTMusicLyricLine(text="Line two", start_time=4250, end_time=6000, id=2),
        ],
    }

    client = YTMClient(ytmusic_factory=lambda _auth=None: fake)

    alb = client.get_album("MPREb_rev")
    assert alb.browse_id == "MPREb_rev"
    assert alb.is_saved is True
    assert len(alb.tracks) == 1
    assert alb.tracks[0].album == "Revival"
    assert alb.tracks[0].album_id == "MPREb_rev"
    assert alb.tracks[0].thumbnail_url == "https://img/revival.jpg"

    art = client.get_artist("UCoasis")
    assert art.channel_id == "UCoasis_sub"
    assert art.is_subscribed is True
    assert len(art.top_songs) == 1
    assert [a.browse_id for a in art.albums] == ["MPREb_a1", "MPREb_s1"]

    pl = client.get_playlist("PL123", limit=50)
    assert pl.author == "Alice"
    assert pl.is_owned is True
    assert pl.tracks[0].is_liked is True
    assert pl.tracks[0].set_video_id == "SET_1"
    assert pl.tracks[0].duration_sec == 200

    watch = client.get_watch_playlist("vid0", limit=10)
    assert len(watch) == 1
    assert watch[0].video_id == "w_next_1"
    assert watch[0].duration_sec == 150

    synced = client.get_lyrics("vid0")
    assert synced is not None
    assert synced.is_synced is True
    assert synced.source == "ytm"
    assert [(line.time_sec, line.text) for line in synced.synced_lines] == [
        (1.5, "Line one"),
        (4.25, "Line two"),
    ]

    # Plain lyrics fallback
    fake.responses["get_lyrics"] = {
        "hasTimestamps": False,
        "source": "LyricFind",
        "lyrics": "Plain line 1\nPlain line 2",
    }
    plain = client.get_lyrics("vid0")
    assert plain is not None
    assert plain.is_synced is False
    assert plain.plain_text == "Plain line 1\nPlain line 2"

    # Missing lyrics browseId -> None
    fake.responses["get_watch_playlist"] = {"tracks": [], "lyrics": None}
    assert client.get_lyrics("vid0") is None


def test_unauthenticated_guard_raises_auth_expired_without_api_calls() -> None:
    fake = FakeYTMusic()
    client = YTMClient(creds=None, ytmusic_factory=lambda _auth=None: fake)

    with pytest.raises(AuthExpiredError):
        client.get_liked_songs()
    with pytest.raises(AuthExpiredError):
        client.get_library_playlists()
    with pytest.raises(AuthExpiredError):
        client.get_library_albums()
    with pytest.raises(AuthExpiredError):
        client.get_library_artists()
    with pytest.raises(AuthExpiredError):
        client.get_history()
    with pytest.raises(AuthExpiredError):
        client.rate_song("v1", "LIKE")
    with pytest.raises(AuthExpiredError):
        client.create_playlist("New")
    with pytest.raises(AuthExpiredError):
        client.edit_playlist("PL1", title="Renamed")
    with pytest.raises(AuthExpiredError):
        client.delete_playlist("PL1")
    with pytest.raises(AuthExpiredError):
        client.add_playlist_items("PL1", ["v1"])
    with pytest.raises(AuthExpiredError):
        client.remove_playlist_items("PL1", [{"videoId": "v1", "setVideoId": "s1"}])
    with pytest.raises(AuthExpiredError):
        client.subscribe_artist("UC1", True)
    with pytest.raises(AuthExpiredError):
        client.rate_playlist("PL1", "LIKE")

    assert fake.calls == []


def test_authenticated_reads_and_mutations() -> None:
    fake = FakeYTMusic()
    fake.responses["get_liked_songs"] = {
        "id": "LM",
        "title": "Liked Music",
        "trackCount": 1,
        "tracks": [{"videoId": "lk1", "title": "Loved", "artists": [{"name": "Band"}]}],
    }
    fake.responses["get_library_playlists"] = [
        {"playlistId": "PL_lib", "title": "My List", "count": "12", "owned": True}
    ]
    fake.responses["get_library_albums"] = [
        {"browseId": "MPREb_lib", "title": "Saved Album", "artists": [{"name": "A"}], "year": "2020"}
    ]
    fake.responses["get_library_artists"] = [
        {"browseId": "UC_lib", "artist": "Saved Artist", "subscribers": "10K"}
    ]
    fake.responses["get_history"] = [
        {"videoId": "h1", "title": "Played Earlier", "artists": [{"name": "H"}], "duration": "2:00"}
    ]
    fake.responses["rate_song"] = {"actions": []}
    fake.responses["create_playlist"] = "PL_created"
    fake.responses["edit_playlist"] = "STATUS_SUCCEEDED"
    fake.responses["delete_playlist"] = "STATUS_SUCCEEDED"
    fake.responses["add_playlist_items"] = {"status": "STATUS_SUCCEEDED", "playlistEditResults": []}
    fake.responses["remove_playlist_items"] = "STATUS_SUCCEEDED"
    fake.responses["subscribe_artist"] = {"actions": []}
    fake.responses["unsubscribe_artists"] = {"actions": []}
    fake.responses["rate_playlist"] = {"actions": []}

    client = YTMClient(creds=_sample_creds(), ytmusic_factory=lambda _auth=None: fake)

    liked = client.get_liked_songs(limit=25)
    assert liked.playlist_id == "LM"
    assert liked.tracks[0].is_liked is True

    pls = client.get_library_playlists(limit=10)
    assert pls[0].playlist_id == "PL_lib"
    assert pls[0].is_owned is True
    assert pls[0].track_count == 12

    albs = client.get_library_albums(limit=10)
    assert albs[0].is_saved is True

    arts = client.get_library_artists(limit=10)
    assert arts[0].channel_id == "UC_lib"
    assert arts[0].name == "Saved Artist"

    hist = client.get_history()
    assert hist[0].video_id == "h1"
    assert hist[0].duration_sec == 120

    assert client.rate_song("v1", "LIKE") is True
    assert client.create_playlist("Mix", "Desc", "UNLISTED") == "PL_created"
    assert client.edit_playlist("PL_created", title="Mix 2", description="New") is True
    assert client.add_playlist_items("PL_created", []) is True
    assert client.add_playlist_items("PL_created", ["v1", "v2"]) is True
    assert client.remove_playlist_items("PL_created", []) is True
    assert client.remove_playlist_items("PL_created", [{"videoId": "v1", "setVideoId": "s1"}]) is True
    assert client.subscribe_artist("UC1", subscribe=True) is True
    assert client.subscribe_artist("UC1", subscribe=False) is True
    assert client.rate_playlist("PL_created", "LIKE") is True
    assert client.delete_playlist("PL_created") is True


@pytest.mark.parametrize(
    "exc",
    [
        YTMusicServerError("Server returned HTTP 401: Unauthorized.\nInvalid credentials"),
        YTMusicServerError("Server returned HTTP 403: Forbidden.\nAccess denied"),
        YTMusicUserError("Please provide authentication before using this function"),
    ],
)
def test_auth_errors_wrapped_to_auth_expired_error(exc: Exception) -> None:
    fake = FakeYTMusic()
    fake.errors["get_liked_songs"] = exc
    client = YTMClient(creds=_sample_creds(), ytmusic_factory=lambda _auth=None: fake)
    with pytest.raises(AuthExpiredError):
        client.get_liked_songs()


def test_http_401_403_wrapped_to_auth_expired_error() -> None:
    fake = FakeYTMusic()
    resp_403 = requests.Response()
    resp_403.status_code = 403
    fake.errors["get_home"] = requests.HTTPError("403 Forbidden", response=resp_403)
    client = YTMClient(ytmusic_factory=lambda _auth=None: fake)
    with pytest.raises(AuthExpiredError):
        client.get_home()


@pytest.mark.parametrize(
    "exc",
    [
        requests.ConnectionError("DNS resolution failed"),
        requests.ReadTimeout("Timed out"),
        OSError("Network is unreachable"),
    ],
)
def test_network_errors_wrapped_to_network_offline_error(exc: Exception) -> None:
    fake = FakeYTMusic()
    fake.errors["search"] = exc
    client = YTMClient(ytmusic_factory=lambda _auth=None: fake)
    with pytest.raises(NetworkOfflineError):
        client.search("boards of canada")


def test_report_playback_online_offline_unauth_and_auth_expired() -> None:
    fake = FakeYTMusic()
    song_payload = {"playbackTracking": {"videostatsPlaybackUrl": {"baseUrl": "https://example"}}}
    fake.responses["get_song"] = song_payload
    fake.responses["add_history_item"] = SimpleNamespace(status_code=204)

    # Unauthenticated -> silent False without calling API
    unauth_client = YTMClient(creds=None, ytmusic_factory=lambda _auth=None: fake)
    assert unauth_client.report_playback("vid_1") is False
    assert fake.calls == []

    # Authenticated online -> calls get_song + add_history_item, returns True
    auth_client = YTMClient(creds=_sample_creds(), ytmusic_factory=lambda _auth=None: fake)
    assert auth_client.report_playback("vid_1") is True
    assert [c[0] for c in fake.calls] == ["get_song", "add_history_item"]
    assert fake.calls[1][1] == (song_payload,)

    # Network offline -> returns False silently
    fake.errors["add_history_item"] = requests.ConnectionError("offline")
    assert auth_client.report_playback("vid_1") is False

    fake.errors.pop("add_history_item")
    fake.errors["get_song"] = requests.Timeout("timeout")
    assert auth_client.report_playback("vid_1") is False
    fake.errors.pop("get_song")

    # 401/403 from get_song -> raises AuthExpiredError
    fake.errors["get_song"] = YTMusicServerError("Server returned HTTP 401: Unauthorized.")
    with pytest.raises(AuthExpiredError):
        auth_client.report_playback("vid_1")
    fake.errors.pop("get_song")

    # 401/403 HTTP status from add_history_item -> raises AuthExpiredError
    fake.responses["add_history_item"] = SimpleNamespace(status_code=403)
    with pytest.raises(AuthExpiredError):
        auth_client.report_playback("vid_1")


def test_errors_never_leak_cookies_or_sapisidhash_in_logs() -> None:
    creds = parse_raw_headers(
        "Cookie: SAPISID=ultra_secret_sapisid_token; __Secure-3PAPISID=ultra_secret_3p_token; SID=ultra_secret_sid_token"
    )
    fake = FakeYTMusic()
    fake.errors["get_liked_songs"] = YTMusicServerError(
        "Server returned HTTP 401: Unauthorized. Cookie: SAPISID=ultra_secret_sapisid_token"
    )

    buf = StringIO()
    handler = logging.StreamHandler(buf)
    handler.addFilter(SecretRedactingFilter())
    cadence_logger = logging.getLogger("cadence")
    cadence_logger.addHandler(handler)
    old_level = cadence_logger.level
    cadence_logger.setLevel(logging.DEBUG)
    try:
        client = YTMClient(creds=creds, ytmusic_factory=lambda _auth=None: fake)
        with pytest.raises(AuthExpiredError):
            client.get_liked_songs()
    finally:
        cadence_logger.removeHandler(handler)
        cadence_logger.setLevel(old_level)

    logs = buf.getvalue()
    assert "ultra_secret_sapisid_token" not in logs
    assert "ultra_secret_3p_token" not in logs
    assert "ultra_secret_sid_token" not in logs
    assert "SAPISIDHASH" not in logs


def test_get_account_info_authenticated_and_guest() -> None:
    from cadence.core.models import AccountInfo

    fake = FakeYTMusic()
    guest = YTMClient(creds=None, ytmusic_factory=lambda _auth=None: fake)
    with pytest.raises(AuthExpiredError):
        guest.get_account_info()

    creds = parse_raw_headers("Cookie: SAPISID=test_sapi")
    fake.responses["get_account_info"] = {
        "accountName": "Ada Lovelace",
        "channelHandle": "@ada",
        "accountPhotoUrl": "https://yt3.ggpht.com/ada.jpg",
    }
    auth_client = YTMClient(creds=creds, ytmusic_factory=lambda _auth=None: fake)
    info = auth_client.get_account_info()
    assert info == AccountInfo(
        account_name="Ada Lovelace",
        channel_handle="@ada",
        avatar_url="https://yt3.ggpht.com/ada.jpg",
    )

    fake.responses["get_account_info"] = {"accountName": "No Handle"}
    info_min = auth_client.get_account_info()
    assert info_min == AccountInfo(
        account_name="No Handle",
        channel_handle=None,
        avatar_url=None,
    )

    fake.responses["get_account_info"] = {}
    assert auth_client.get_account_info() is None


def test_get_lyrics_falls_back_to_plain_on_http_400_and_restores_web_context() -> None:
    creds = parse_raw_headers("Cookie: SAPISID=test_sapi")
    fake = FakeYTMusic()
    fake.context = {"client": {"clientName": "WEB_REMIX", "clientVersion": "1.0"}}
    fake.responses["get_watch_playlist"] = {"lyrics": "MPLYt_abc"}

    def _lyrics_handler(browse_id: str, timestamps: bool | None = False) -> Any:
        if timestamps:
            fake.context["client"]["clientName"] = "ANDROID_MUSIC"
            raise YTMusicServerError("Server returned HTTP 400: Bad Request.")
        return {"lyrics": "Fallback plain lyrics", "hasTimestamps": False}

    fake.responses["get_lyrics"] = _lyrics_handler

    client = YTMClient(creds=creds, ytmusic_factory=lambda _auth=None: fake)
    lyrics = client.get_lyrics("vid_400")
    assert lyrics is not None
    assert lyrics.plain_text == "Fallback plain lyrics"
    assert lyrics.is_synced is False
    assert fake.context["client"]["clientName"] == "WEB_REMIX"


def test_search_falls_back_to_public_client_on_http_400() -> None:
    creds = parse_raw_headers("Cookie: SAPISID=test_sapi")
    auth_fake = FakeYTMusic()
    pub_fake = FakeYTMusic()
    auth_fake.errors["search"] = YTMusicServerError("Server returned HTTP 400: Bad Request.")
    pub_fake.responses["search"] = [
        {"resultType": "song", "videoId": "v_pub", "title": "Dhurandhar", "artists": [{"name": "Artist"}]}
    ]

    def _factory(auth: Any = None) -> FakeYTMusic:
        return pub_fake if auth is None else auth_fake

    client = YTMClient(creds=creds, ytmusic_factory=_factory)
    results = client.search("dhuran")
    assert len(results.songs) == 1
    assert results.songs[0].video_id == "v_pub"
    assert results.songs[0].title == "Dhurandhar"


def test_get_lyrics_uses_public_timestamped_fallback_for_synced_lyrics() -> None:
    creds = parse_raw_headers("Cookie: SAPISID=test_sapi")
    auth_fake = FakeYTMusic()
    pub_fake = FakeYTMusic()

    auth_fake.responses["get_watch_playlist"] = {"lyrics": "MPLYt_sync"}
    auth_fake.errors["get_lyrics"] = YTMusicServerError("Server returned HTTP 400: Bad Request.")
    pub_fake.responses["get_lyrics"] = {
        "hasTimestamps": True,
        "lyrics": [
            {"start_time": 12000, "text": "Synced line one"},
            {"start_time": 24000, "text": "Synced line two"},
        ],
    }

    client = YTMClient(
        creds=creds,
        ytmusic_factory=lambda auth=None: pub_fake if auth is None else auth_fake,
    )
    lyrics = client.get_lyrics("vid_sync")
    assert lyrics is not None
    assert lyrics.is_synced is True
    assert len(lyrics.synced_lines) == 2
    assert lyrics.synced_lines[0].time_sec == 12.0
    assert lyrics.synced_lines[0].text == "Synced line one"
