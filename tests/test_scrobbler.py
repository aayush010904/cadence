"""Unit tests for cadence.core.scrobbler."""

from __future__ import annotations

import ast
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadence.core.logging_utils import SecretRedactingFilter
from cadence.core.models import Track
from cadence.core.scrobbler import LISTENBRAINZ_SUBMIT_URL, ListenBrainzScrobbler
from cadence.core.storage import Storage


def _make_track(video_id: str = "vid_1", duration_sec: int = 200) -> Track:
    return Track(
        video_id=video_id,
        title="Digital Love",
        artists=["Daft Punk"],
        album="Discovery",
        duration_sec=duration_sec,
    )


def test_scrobbler_module_has_zero_gtk_imports() -> None:
    src = Path(__file__).resolve().parents[1] / "cadence" / "core" / "scrobbler.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    forbidden = {"Gtk", "Adw", "Gdk", "Gsk", "Pango", "Graphene"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not any(f in alias.name for f in forbidden)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not any(f in mod for f in forbidden)
            for alias in node.names:
                assert alias.name not in forbidden


def test_should_scrobble_thresholds(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        scrobbler = ListenBrainzScrobbler(storage, token_provider=lambda: None)
        assert scrobbler.should_scrobble(0, 100.0) is False
        assert scrobbler.should_scrobble(-10, 10.0) is False
        assert scrobbler.should_scrobble(200, 0.0) is False
        assert scrobbler.should_scrobble(200, 99.9) is False
        assert scrobbler.should_scrobble(200, 100.0) is True
        # 4-minute (240s) cap for long tracks
        assert scrobbler.should_scrobble(600, 239.9) is False
        assert scrobbler.should_scrobble(600, 240.0) is True
    finally:
        storage.close()


def test_privacy_invariant_zero_http_or_queue_when_disabled_or_no_token(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    http_calls: list[dict[str, object]] = []

    def forbidden_post(url: str, json=None, headers=None, timeout=10.0):
        http_calls.append({"url": url, "json": json, "headers": headers})
        raise AssertionError("ListenBrainz HTTP POST must not occur when disabled/no token")

    try:
        track = _make_track()

        # Case 1: Disabled even with valid token
        s_disabled = ListenBrainzScrobbler(
            storage,
            token_provider=lambda: "secret-lb-token-123456",
            enabled_provider=False,
            http_post=forbidden_post,
        )
        assert s_disabled.notify_playing_now(track) is False
        assert s_disabled.maybe_scrobble(track, elapsed_sec=150.0, listened_at=1700000000) is False
        assert s_disabled.flush_pending() == 0
        assert http_calls == []
        assert storage.list_pending_scrobbles() == []

        # Case 2: Enabled but empty/None token
        for empty_token in (None, "", "   "):
            s_no_tok = ListenBrainzScrobbler(
                storage,
                token_provider=lambda tok=empty_token: tok,
                enabled_provider=True,
                http_post=forbidden_post,
            )
            assert s_no_tok.notify_playing_now(track) is False
            assert s_no_tok.maybe_scrobble(track, elapsed_sec=150.0, listened_at=1700000000) is False
            assert s_no_tok.flush_pending() == 0
        assert http_calls == []
        assert storage.list_pending_scrobbles() == []
    finally:
        storage.close()


def test_playing_now_and_scrobble_success(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    posts: list[tuple[str, dict[str, object], dict[str, str]]] = []

    def fake_post(url: str, json=None, headers=None, timeout=10.0):
        posts.append((url, json, headers))
        return SimpleNamespace(status_code=200)

    try:
        scrobbler = ListenBrainzScrobbler(
            storage,
            token_provider=lambda: "lb-user-token-xyz",
            enabled_provider=True,
            http_post=fake_post,
        )
        track = _make_track()

        assert scrobbler.notify_playing_now(track) is True
        assert posts[0][0] == LISTENBRAINZ_SUBMIT_URL
        assert posts[0][2]["Authorization"] == "Token lb-user-token-xyz"
        assert posts[0][1]["listen_type"] == "playing_now"

        # Below threshold: no HTTP call
        assert scrobbler.maybe_scrobble(track, elapsed_sec=50.0) is False
        assert len(posts) == 1

        # Threshold met
        assert scrobbler.maybe_scrobble(track, elapsed_sec=120.0, listened_at=1700001234) is True
        assert len(posts) == 2
        assert posts[1][1]["listen_type"] == "single"
        payload_item = posts[1][1]["payload"][0]
        assert payload_item["listened_at"] == 1700001234
        assert payload_item["track_metadata"]["track_name"] == "Digital Love"
        assert payload_item["track_metadata"]["artist_name"] == "Daft Punk"
        assert payload_item["track_metadata"]["release_name"] == "Discovery"
        assert storage.list_pending_scrobbles() == []
    finally:
        storage.close()


def test_offline_queue_and_flush_pending_and_no_token_in_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    secret_token = "lb-super-secret-token-987654"
    should_fail = True
    posts: list[dict[str, object]] = []

    def fake_post(url: str, json=None, headers=None, timeout=10.0):
        if should_fail:
            raise ConnectionError("offline")
        posts.append(json)
        return SimpleNamespace(status_code=200)

    cadence_logger = logging.getLogger("cadence")
    redacting_filter = SecretRedactingFilter()
    cadence_logger.addFilter(redacting_filter)
    try:
        with caplog.at_level(logging.DEBUG, logger="cadence"):
            scrobbler = ListenBrainzScrobbler(
                storage,
                token_provider=lambda: secret_token,
                enabled_provider=True,
                http_post=fake_post,
            )
            t1 = _make_track("v1", 200)
            t2 = _make_track("v2", 200)

            assert scrobbler.maybe_scrobble(t1, 150.0, listened_at=1700000001) is False
            assert scrobbler.maybe_scrobble(t2, 150.0, listened_at=1700000002) is False
            pending = storage.list_pending_scrobbles()
            assert [p["video_id"] for p in pending] == ["v1", "v2"]

            # Still offline: flush fails and increments attempts
            assert scrobbler.flush_pending() == 0
            pending_after_fail = storage.list_pending_scrobbles()
            assert len(pending_after_fail) == 2
            assert all(p["attempts"] == 1 for p in pending_after_fail)

            # Back online: flush succeeds and clears pending queue
            should_fail = False
            assert scrobbler.flush_pending() == 2
            assert len(posts) == 2
            assert storage.list_pending_scrobbles() == []

        assert secret_token not in caplog.text
    finally:
        cadence_logger.removeFilter(redacting_filter)
        storage.close()
