"""Adversarial security, privacy, concurrency, and edge-case regression tests."""

from __future__ import annotations

import contextlib
import io
import logging
import os
from pathlib import Path
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import gi
import pytest
import requests

gi.require_version("GLib", "2.0")
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

from cadence.audio.mpris import NO_TRACK_PATH, build_mpris_metadata, mpris_track_id
from cadence.audio.player import AudioPlayer, PlaybackState
from cadence.core.auth import (
    AuthCredentials,
    FileCredentialStore,
    build_ytmusicapi_headers,
    ephemeral_cookie_file,
    import_from_firefox,
    parse_raw_headers,
)
from cadence.core.logging_utils import (
    SecretRedactingFilter,
    configure_logging,
    register_secret_for_redaction,
)
from cadence.core.lyrics import LyricsService
from cadence.core.models import AudioQuality, Lyrics, Playlist, Track
from cadence.core.queue import QueueManager
from cadence.core.scrobbler import ListenBrainzScrobbler
from cadence.core.storage import Storage
from cadence.core.stream_resolver import StreamResolver
from cadence.core.workers import WorkerPool
from cadence.ui.artwork import ArtworkCache


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_permissive_umask_enforces_0700_dirs_and_0600_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All Cadence dirs must be 0o700 and sensitive/cache files 0o600 even under umask 0o000."""
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(mode=0o777)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

    old_umask = os.umask(0o000)
    try:
        data_dir = tmp_path / "data" / "cadence"
        cache_dir = tmp_path / "cache" / "cadence"
        config_dir = tmp_path / "config" / "cadence"

        storage = Storage(data_dir=data_dir, cache_dir=cache_dir)
        storage.save_playback_state({"pos": 1.5})
        storage.enqueue_scrobble("vid1", "Title", "Artist", "Album", 1700000000)

        for secure_dir in (
            data_dir,
            data_dir / "downloads",
            cache_dir,
            cache_dir / "artwork",
        ):
            assert _mode(secure_dir) == 0o700

        for db_file in (
            data_dir / "cadence.db",
            data_dir / "cadence.db-wal",
            data_dir / "cadence.db-shm",
        ):
            assert db_file.exists()
            assert _mode(db_file) == 0o600

        cred_store = FileCredentialStore(config_dir=config_dir)
        cred_store.set("ytm_auth", '{"cookie_header":"SAPISID=umask_secret_123"}')
        assert _mode(config_dir) == 0o700
        assert _mode(config_dir / "credentials.json") == 0o600

        pool = WorkerPool(max_workers=2, dispatcher=lambda cb: cb())

        class _FakeResp:
            content = b"\xff\xd8\xff\xe0JPEG"

            def raise_for_status(self) -> None:
                pass

        art = ArtworkCache(
            cache_dir=cache_dir / "artwork",
            worker_pool=pool,
            http_get=lambda _u, timeout=15: _FakeResp(),
        )
        got: list[Path] = []
        done = threading.Event()
        art.fetch("https://lh3.googleusercontent.com/art-umask", lambda p: (got.append(p), done.set()))
        assert done.wait(timeout=5.0)
        assert _mode(got[0]) == 0o600

        creds = AuthCredentials(
            cookie_header="SAPISID=umask_cookie_secret",
            netscape_cookies=".youtube.com\tTRUE\t/\tTRUE\t1999999999\tSAPISID\tumask_cookie_secret\n",
        )

        class _PermissiveYDL:
            def __init__(self, opts: dict) -> None:
                self.opts = opts

            def __enter__(self) -> _PermissiveYDL:
                return self

            def __exit__(self, *args: object) -> None:
                pass

            def extract_info(self, _url: str, download: bool = False) -> dict:
                target = Path(self.opts["outtmpl"].replace("%(ext)s", "opus"))
                target.write_bytes(b"OggS-audio")
                os.chmod(target, 0o666)
                cookie_p = Path(self.opts["cookiefile"])
                assert _mode(cookie_p.parent) == 0o700
                assert _mode(cookie_p) == 0o600
                return {"ext": "opus", "acodec": "opus", "abr": 160, "filepath": str(target)}

        resolver = StreamResolver(
            storage=storage,
            creds_provider=lambda: creds,
            ydl_factory=_PermissiveYDL,
        )
        dl_path = resolver.download_track(
            Track(video_id="umask_vid", title="T", artists=["A"]),
            quality=AudioQuality.BEST,
            explicit=True,
        )
        assert _mode(dl_path) == 0o600

        with ephemeral_cookie_file(creds) as cookie_path:
            assert cookie_path is not None and cookie_path.exists()
            assert _mode(cookie_path) == 0o600
            normal_path = cookie_path
        assert not normal_path.exists()

        exc_path: Path | None = None
        with pytest.raises(RuntimeError):
            with ephemeral_cookie_file(creds) as cookie_path2:
                assert cookie_path2 is not None and cookie_path2.exists()
                assert _mode(cookie_path2) == 0o600
                exc_path = cookie_path2
                raise RuntimeError("simulated yt-dlp failure")
        assert exc_path is not None and not exc_path.exists()

        storage.close()
        pool.shutdown()
    finally:
        os.umask(old_umask)


def test_secret_redacting_filter_redacts_exception_tracebacks_on_single_handler() -> None:
    """logger.exception() on a single-handler logger must redact secrets inside exc_info."""
    sapi = "SAPISID_EXC_SECRET_999999"
    sid = "SID_EXC_SECRET_777777"
    lb_tok = "LB_TOKEN_EXC_SECRET_888888"
    register_secret_for_redaction(lb_tok)
    creds = parse_raw_headers(f"Cookie: SAPISID={sapi}; SID={sid}")
    hdrs = build_ytmusicapi_headers(creds, timestamp=1700000000)

    buf = io.StringIO()
    isolated_logger = logging.getLogger("cadence.test.single_handler_exc")
    isolated_logger.handlers.clear()
    isolated_logger.filters.clear()
    isolated_logger.propagate = False
    isolated_logger.setLevel(logging.DEBUG)

    handler = logging.StreamHandler(buf)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.addFilter(SecretRedactingFilter())
    isolated_logger.addHandler(handler)

    try:
        raise RuntimeError(
            f"Auth failed: Authorization: {hdrs['Authorization']} "
            f"Cookie: {creds.cookie_header} Token {lb_tok}"
        )
    except RuntimeError:
        isolated_logger.exception("Request failed")

    output = buf.getvalue()
    assert "Traceback" in output
    for secret in (sapi, sid, lb_tok, hdrs["Authorization"].split()[1]):
        assert secret not in output, f"Secret {secret!r} leaked in exception traceback:\n{output}"


def test_secret_redaction_and_formatter_safety_with_percent_and_url_encoded(
    tmp_path: Path,
) -> None:
    """Percent-encoded and printf-like secrets must never leak or crash Formatter."""
    sapi = "sapi_%s_%d_%(name)s_%3D_secret987"
    p3 = "3p_%s_%3D_secret654"
    lb_tok = "lbtoken-%s-%d-%3D-xyz999"
    register_secret_for_redaction("manual_%s_secret_abc")
    creds = parse_raw_headers(f"Cookie: SAPISID={sapi}; __Secure-3PAPISID={p3}")
    hdrs = build_ytmusicapi_headers(creds, timestamp=1700000000)

    buf = io.StringIO()
    log = logging.getLogger("cadence.test.percent_safe")
    log.handlers.clear()
    log.filters.clear()
    log.propagate = False
    log.setLevel(logging.DEBUG)
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.addFilter(SecretRedactingFilter())
    log.addHandler(handler)

    storage = Storage(tmp_path / "d", tmp_path / "c")
    scrobbler = ListenBrainzScrobbler(
        storage=storage,
        token_provider=lambda: lb_tok,
        enabled_provider=True,
        http_post=lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError(f"POST Authorization: Token {lb_tok}")
        ),
    )
    track = Track(video_id="vsec", title="T", artists=["A"], duration_sec=200)
    scrobbler.notify_playing_now(track)
    scrobbler.maybe_scrobble(track, elapsed_sec=120.0)

    class _NoisyYDL:
        def __init__(self, opts: dict) -> None:
            self.opts = opts

        def __enter__(self) -> _NoisyYDL:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def extract_info(self, _url: str, download: bool = False) -> dict:
            self.opts["logger"].error(f"Cookie: SAPISID={sapi} Token {lb_tok}")
            return {"url": "https://rr1.googlevideo.com/stream", "ext": "opus", "acodec": "opus"}

    resolver = StreamResolver(storage=storage, creds_provider=lambda: creds, ydl_factory=_NoisyYDL)
    out_cap, err_cap = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_cap), contextlib.redirect_stderr(err_cap):
        resolver.resolve("vsec")
        log.info("Headers: %s", hdrs)
        log.info(creds.cookie_header)
        log.info("URL: https://example.com/?c=SAPISID%3Durl_secret_777&x=1")
        log.info("Args: %s %s", lb_tok, "manual_%s_secret_abc")

    assert out_cap.getvalue() == ""
    assert err_cap.getvalue() == ""
    text = buf.getvalue()
    for secret in (
        sapi,
        p3,
        lb_tok,
        "manual_%s_secret_abc",
        "url_secret_777",
        hdrs["Authorization"].split()[1],
    ):
        assert secret not in text
    storage.close()


def test_third_party_network_isolation_when_disabled(tmp_path: Path) -> None:
    """Disabled LRCLIB and ListenBrainz must attempt zero outbound HTTP or socket calls."""
    calls: list[tuple[str, str]] = []

    storage = Storage(tmp_path / "d", tmp_path / "c")
    storage.enqueue_scrobble("v1", "Song", "Artist", "Album", 1700000000)

    class _StubYTM:
        def get_lyrics(self, _vid: str) -> Lyrics:
            return Lyrics(plain_text="ytm lyrics", source="ytm")

    with (
        patch.object(requests, "get", side_effect=lambda u, *a, **k: calls.append(("GET", str(u)))),
        patch.object(requests, "post", side_effect=lambda u, *a, **k: calls.append(("POST", str(u)))),
        patch.object(
            requests.Session,
            "request",
            side_effect=lambda _s, m, u, *a, **k: calls.append((m, str(u))),
        ),
        patch.object(
            socket,
            "create_connection",
            side_effect=lambda addr, *a, **k: calls.append(("SOCKET", str(addr))),
        ),
    ):
        lyrics_svc = LyricsService(ytm_client=_StubYTM(), lrclib_enabled=False)
        res = lyrics_svc.get_lyrics(Track(video_id="v1", title="Song", artists=["Artist"], duration_sec=200))
        assert res is not None and res.source == "ytm"

        scrobbler = ListenBrainzScrobbler(
            storage=storage,
            token_provider=lambda: "lb-token-should-not-be-sent",
            enabled_provider=False,
        )
        t = Track(video_id="v1", title="Song", artists=["Artist"], duration_sec=200)
        assert scrobbler.notify_playing_now(t) is False
        assert scrobbler.maybe_scrobble(t, elapsed_sec=150.0) is False
        assert scrobbler.flush_pending() == 0
        assert len(storage.list_pending_scrobbles()) == 1

    assert calls == []
    storage.close()


def test_concurrent_storage_and_playlist_delete_download(tmp_path: Path) -> None:
    """8-thread concurrent Storage reads/writes + delete_download on playlist-referenced track."""
    storage = Storage(tmp_path / "d", tmp_path / "c")
    pl = Playlist(playlist_id="PL_CONC", title="Concurrent Playlist")
    shared = Track(video_id="shared_vid", title="Shared", artists=["Art"], duration_sec=180)
    storage.sync_downloaded_playlist(pl, [shared])
    shared_path = storage.downloads_dir / "shared_vid.opus"
    shared_path.write_bytes(b"audio")
    storage.save_downloaded_track(shared, shared_path, "opus", 128, explicit=True)

    errors: list[Exception] = []
    barrier = threading.Barrier(8)

    def _worker(tid: int) -> None:
        try:
            barrier.wait(timeout=5)
            for idx in range(20):
                t = Track(video_id=f"t_{tid}_{idx}", title=f"T{idx}", artists=["A"], duration_sec=120)
                fp = storage.downloads_dir / f"t_{tid}_{idx}.opus"
                fp.write_bytes(b"x" * 32)
                storage.save_downloaded_track(t, fp, "opus", 128, explicit=(idx % 2 == 0))
                storage.touch_track_played(t.video_id)
                storage.list_downloads(explicit_only=False)
                storage.get_local_audio_path(t.video_id)
                if tid == 0 and idx == 5:
                    storage.delete_download("shared_vid")
                if tid == 1 and idx % 4 == 0:
                    storage.list_downloaded_playlists()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=30)

    assert not errors
    assert not shared_path.exists()
    pls = storage.list_downloaded_playlists()
    assert len(pls) == 1 and pls[0].tracks[0].video_id == "shared_vid"
    assert pls[0].tracks[0].local_path is None
    storage.close()


def test_import_from_firefox_with_cross_process_exclusive_lock(tmp_path: Path) -> None:
    """import_from_firefox succeeds even while another process holds BEGIN EXCLUSIVE."""
    ff_dir = tmp_path / "ff"
    ff_dir.mkdir(mode=0o700)
    db_path = ff_dir / "cookies.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        "CREATE TABLE moz_cookies (host TEXT, path TEXT, isSecure INTEGER, expiry INTEGER, name TEXT, value TEXT)"
    )
    conn.execute(
        "INSERT INTO moz_cookies VALUES ('.youtube.com', '/', 1, 1999999999, 'SAPISID', 'locked_sapi_val')"
    )
    conn.commit()
    conn.close()

    locker_code = (
        f"import sqlite3, time\n"
        f"c = sqlite3.connect({str(db_path)!r}, isolation_level=None)\n"
        f"c.execute('BEGIN EXCLUSIVE;')\n"
        f"c.execute(\"INSERT INTO moz_cookies VALUES ('.youtube.com','/',1,1999999999,'SID','uncommitted')\")\n"
        f"print('LOCKED', flush=True)\n"
        f"time.sleep(3.0)\n"
        f"c.execute('ROLLBACK;')\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", locker_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "LOCKED"
        creds = import_from_firefox(ff_dir)
        assert "SAPISID=locked_sapi_val" in creds.cookie_header
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_mpris_track_id_and_metadata_edge_cases() -> None:
    """Tricky YouTube IDs produce valid, collision-free D-Bus object paths."""
    seen: set[str] = set()
    for vid in ("-a_b-c123", "_", "_5f_", "a/b\\c d:e", "üñîçødé-1"):
        tid = mpris_track_id(vid)
        assert GLib.Variant.is_object_path(tid)
        assert tid not in seen
        seen.add(tid)
        meta = build_mpris_metadata(Track(video_id=vid, title="T", artists=["A"], duration_sec=90))
        assert GLib.Variant("a{sv}", meta) is not None

    for empty in ("", None):
        assert mpris_track_id(empty) == NO_TRACK_PATH
    assert GLib.Variant("a{sv}", build_mpris_metadata(None)) is not None


def test_audio_player_gapless_keeps_active_track_synced_when_queue_removed_before_stream_start(
    tmp_path: Path,
) -> None:
    """Removing the prefetched track from queue before STREAM_START must not desync active_track vs stream."""
    Gst.init(None)

    class _FakePlaybin:
        def __init__(self) -> None:
            self.props: dict[str, object] = {"uri": None, "volume": 1.0}
            self.state = Gst.State.NULL

        def set_property(self, name: str, value: object) -> None:
            self.props[name] = value

        def get_property(self, name: str) -> object:
            return self.props.get(name)

        def set_state(self, state: Gst.State) -> Gst.StateChangeReturn:
            self.state = state
            return Gst.StateChangeReturn.SUCCESS

        def query_position(self, _fmt: Gst.Format) -> tuple[bool, int]:
            return (True, 0)

        def query_duration(self, _fmt: Gst.Format) -> tuple[bool, int]:
            return (True, 180_000_000_000)

        def seek_simple(self, *_args: object) -> bool:
            return True

        def connect(self, *_args: object) -> int:
            return 1

        def get_bus(self) -> None:
            return None

    class _FakeYDL:
        def __init__(self, _opts: dict) -> None:
            pass

        def __enter__(self) -> _FakeYDL:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def extract_info(self, url: str, download: bool = False) -> dict:
            vid = url.rsplit("=", 1)[-1]
            return {"url": f"https://rr.googlevideo.com/{vid}", "ext": "opus", "acodec": "opus"}

    storage = Storage(tmp_path / "d", tmp_path / "c")
    pool = WorkerPool(max_workers=2, dispatcher=lambda cb: cb())
    pb = _FakePlaybin()
    resolver = StreamResolver(storage=storage, ydl_factory=_FakeYDL)
    player = AudioPlayer(
        queue=QueueManager(autoplay=False),
        resolver=resolver,
        storage=storage,
        worker_pool=pool,
        playbin_factory=lambda: pb,
    )

    t1 = Track(video_id="v1", title="One", artists=["A"], duration_sec=180)
    t2 = Track(video_id="v2", title="Two", artists=["A"], duration_sec=180)
    t3 = Track(video_id="v3", title="Three", artists=["A"], duration_sec=180)
    player.play_queue([t1, t2, t3], start_index=0)

    deadline = time.time() + 5.0
    while time.time() < deadline:
        with player._lock:
            if player._prefetched_stream is not None:
                break
        time.sleep(0.01)

    player._on_about_to_finish(pb)
    # Remove v2 after about-to-finish already set playbin URI to v2, before STREAM_START arrives
    player.queue.remove_at(1)
    player.handle_bus_message(Gst.Message.new_stream_start(None))

    cur_track = player.current_track
    with player._lock:
        cur_stream = player._current_stream

    assert cur_track is not None and cur_stream is not None
    assert cur_track.video_id == cur_stream.video_id

    player.shutdown()
    storage.close()
    pool.shutdown()
