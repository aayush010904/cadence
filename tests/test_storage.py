"""Unit tests for cadence.core.storage and cadence.core.workers."""

from __future__ import annotations

from concurrent.futures import Future
import os
from pathlib import Path
import stat
import threading
import time

import pytest

from cadence.core.models import (
    AudioQuality,
    LyricLine,
    Lyrics,
    Playlist,
    RepeatMode,
    Track,
)
from cadence.core.storage import Storage, ensure_secure_dir, ensure_secure_file
from cadence.core.workers import WorkerPool


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _make_track(video_id: str, title: str | None = None) -> Track:
    return Track(
        video_id=video_id,
        title=title or f"Track {video_id}",
        artists=["Artist A", "Artist B"],
        album="Test Album",
        album_id="MPREb_test",
        duration_sec=200,
        thumbnail_url=f"https://example.com/{video_id}.jpg",
    )


def test_secure_permissions_override_permissive_umask(tmp_path: Path) -> None:
    old_umask = os.umask(0o000)
    try:
        data_dir = tmp_path / "data"
        cache_dir = tmp_path / "cache"
        storage = Storage(data_dir=data_dir, cache_dir=cache_dir)
        try:
            assert _mode(data_dir) == 0o700
            assert _mode(data_dir / "downloads") == 0o700
            assert _mode(cache_dir) == 0o700
            assert _mode(cache_dir / "artwork") == 0o700
            assert _mode(storage.db_path) == 0o600

            storage.save_playback_state({"index": 0, "position_sec": 12.5})
            for sidecar in (
                Path(f"{storage.db_path}-wal"),
                Path(f"{storage.db_path}-shm"),
            ):
                if sidecar.exists():
                    assert _mode(sidecar) == 0o600

            audio_file = storage.downloads_dir / "vid1.opus"
            audio_file.write_bytes(b"0" * 1024)
            os.chmod(audio_file, 0o644)
            storage.save_downloaded_track(
                _make_track("vid1"),
                audio_file,
                codec="opus",
                bitrate=160,
                explicit=True,
            )
            assert _mode(audio_file) == 0o600
        finally:
            storage.close()

        assert _mode(storage.db_path) == 0o600
        for sidecar in (
            Path(f"{storage.db_path}-wal"),
            Path(f"{storage.db_path}-shm"),
        ):
            if sidecar.exists():
                assert _mode(sidecar) == 0o600

        extra_dir = ensure_secure_dir(tmp_path / "extra_dir")
        assert _mode(extra_dir) == 0o700
        extra_file = tmp_path / "extra_file"
        extra_file.write_text("secret", encoding="utf-8")
        os.chmod(extra_file, 0o666)
        ensure_secure_file(extra_file)
        assert _mode(extra_file) == 0o600
    finally:
        os.umask(old_umask)


def test_explicit_download_preserved_and_delete_download_with_playlist_fk(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        t1 = _make_track("vid1")
        t2 = _make_track("vid2")
        pl = Playlist(playlist_id="PL1", title="Roadtrip", is_owned=True)

        f1 = storage.downloads_dir / "vid1.opus"
        f2 = storage.downloads_dir / "vid2.opus"
        f1.write_bytes(b"a" * 512)
        f2.write_bytes(b"b" * 256)

        storage.save_downloaded_track(t1, f1, codec="opus", bitrate=160, explicit=True)
        # Re-saving as auto-cache (explicit=False) must preserve explicit=True.
        storage.save_downloaded_track(t1, f1, codec="opus", bitrate=160, explicit=False)
        storage.save_downloaded_track(t2, f2, codec="opus", bitrate=128, explicit=False)

        explicit_tracks = storage.list_downloads(explicit_only=True)
        assert [t.video_id for t in explicit_tracks] == ["vid1"]
        assert explicit_tracks[0].is_explicit_download is True
        assert storage.get_downloads_bytes() == 512
        assert storage.get_auto_cache_bytes() == 256

        # Reference vid1 and vid2 in a downloaded playlist.
        to_dl, removed = storage.sync_downloaded_playlist(pl, [t1, t2])
        assert to_dl == []
        assert removed == []

        # Deleting download for vid1 must succeed even though playlist_tracks references vid1.
        storage.delete_download("vid1")
        assert not f1.exists()
        assert storage.get_local_audio_path("vid1") is None
        assert storage.list_downloads(explicit_only=True) == []

        playlists = storage.list_downloaded_playlists()
        assert len(playlists) == 1
        assert [t.video_id for t in playlists[0].tracks] == ["vid1", "vid2"]
        assert playlists[0].tracks[0].local_path is None
        assert playlists[0].tracks[1].local_path == f2
    finally:
        storage.close()


def test_lru_eviction_protects_explicit_and_protected_ids(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        # Three auto-cached tracks of 100 bytes each + one explicit download of 100 bytes.
        for idx, vid in enumerate(["old", "protected", "recent", "explicit"]):
            p = storage.downloads_dir / f"{vid}.opus"
            p.write_bytes(b"x" * 100)
            storage.save_downloaded_track(
                _make_track(vid),
                p,
                codec="opus",
                bitrate=128,
                explicit=(vid == "explicit"),
            )
            storage.touch_track_played(vid, timestamp=1000.0 + idx * 10)

        # Make "protected" the oldest, "old" second oldest, "recent" newest.
        storage.touch_track_played("protected", timestamp=500.0)
        storage.touch_track_played("old", timestamp=600.0)
        storage.touch_track_played("recent", timestamp=900.0)

        evicted = storage.evict_auto_cache(
            max_bytes=250,
            protected_video_ids={"protected"},
        )
        assert evicted == 1
        assert storage.get_local_audio_path("old") is None
        assert storage.get_local_audio_path("protected") is not None
        assert storage.get_local_audio_path("recent") is not None
        assert storage.get_local_audio_path("explicit") is not None
        assert storage.get_auto_cache_bytes() == 200  # only protected + recent

        # Evict down to 150 bytes; protected stays, recent gets evicted.
        evicted2 = storage.evict_auto_cache(
            max_bytes=150,
            protected_video_ids={"protected"},
        )
        assert evicted2 == 1
        assert storage.get_local_audio_path("recent") is None
        assert storage.get_local_audio_path("protected") is not None
        assert storage.get_local_audio_path("explicit") is not None

        # clear_auto_cache respects protected_video_ids and explicit downloads.
        assert storage.clear_auto_cache(protected_video_ids={"protected"}) == 0
        assert storage.clear_auto_cache() == 1
        assert storage.get_local_audio_path("protected") is None
        assert storage.get_local_audio_path("explicit") is not None
    finally:
        storage.close()


def test_playback_state_and_scrobble_queue_round_trip(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        assert storage.load_playback_state() is None
        state = {
            "tracks": [_make_track("v1").to_dict()],
            "current_index": 0,
            "position_sec": 42.25,
            "repeat_mode": "all",
            "shuffle": True,
        }
        storage.save_playback_state(state)
        loaded = storage.load_playback_state()
        assert loaded == state

        id1 = storage.enqueue_scrobble("v1", "Song 1", "Artist 1", "Album 1", 1700000001)
        id2 = storage.enqueue_scrobble("v2", "Song 2", "Artist 2", None, 1700000002)
        pending = storage.list_pending_scrobbles()
        assert [row["id"] for row in pending] == [id1, id2]

        storage.mark_scrobble_failed(id1)
        pending_after_fail = storage.list_pending_scrobbles()
        assert pending_after_fail[0]["attempts"] == 1
        assert pending_after_fail[0]["last_error_at"] is not None

        storage.mark_scrobble_sent(id1)
        popped = storage.pop_pending_scrobbles(limit=10)
        assert [row["id"] for row in popped] == [id2]
        assert storage.list_pending_scrobbles() == []
    finally:
        storage.close()


def test_sync_downloaded_playlist_diff(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        t1 = _make_track("v1")
        t2 = _make_track("v2")
        t3 = _make_track("v3")
        f1 = storage.downloads_dir / "v1.opus"
        f1.write_bytes(b"111")
        storage.save_downloaded_track(t1, f1, codec="opus", bitrate=160, explicit=True)

        pl = Playlist(playlist_id="PL_DIFF", title="Favorites")
        to_dl1, removed1 = storage.sync_downloaded_playlist(pl, [t1, t2])
        assert [t.video_id for t in to_dl1] == ["v2"]
        assert removed1 == []

        to_dl2, removed2 = storage.sync_downloaded_playlist(pl, [t1, t3])
        assert [t.video_id for t in to_dl2] == ["v3"]
        assert removed2 == ["v2"]

        downloaded_playlists = storage.list_downloaded_playlists()
        assert len(downloaded_playlists) == 1
        assert [t.video_id for t in downloaded_playlists[0].tracks] == ["v1", "v3"]
    finally:
        storage.close()


def test_concurrent_storage_thread_access(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    errors: list[Exception] = []

    def worker(worker_idx: int) -> None:
        try:
            for item in range(10):
                vid = f"w{worker_idx}_{item}"
                p = storage.downloads_dir / f"{vid}.opus"
                p.write_bytes(b"z" * 64)
                storage.save_downloaded_track(
                    _make_track(vid),
                    p,
                    codec="opus",
                    bitrate=128,
                    explicit=False,
                )
                storage.touch_track_played(vid)
                storage.enqueue_scrobble(vid, vid, "Artist", None, 1700000000 + item)
                _ = storage.get_local_audio_path(vid)
        except Exception as exc:
            errors.append(exc)

    try:
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        assert errors == []
        assert len(storage.list_downloads(explicit_only=False)) == 40
        assert len(storage.list_pending_scrobbles(limit=100)) == 40
    finally:
        storage.close()


def test_worker_pool_dispatch_and_cancel_key_generation() -> None:
    dispatched: list[str] = []
    pool = WorkerPool(max_workers=2, dispatcher=lambda cb: cb())
    try:
        done = threading.Event()

        def ok_task(x: int) -> int:
            return x * 2

        fut: Future[int] = pool.submit(
            ok_task,
            21,
            on_success=lambda res: (dispatched.append(f"ok:{res}"), done.set()),
            cancel_key="search",
        )
        assert done.wait(timeout=2.0)
        assert fut.result(timeout=2.0) == 42
        assert dispatched == ["ok:42"]

        # Cancel generation while task is blocked, ensuring stale callback is dropped.
        gate = threading.Event()
        stale_called: list[bool] = []

        def slow_task() -> str:
            gate.wait(timeout=2.0)
            return "stale"

        pool.submit(
            slow_task,
            on_success=lambda _res: stale_called.append(True),
            cancel_key="search",
        )
        pool.cancel_key_generation("search")
        gate.set()
        time.sleep(0.05)
        assert stale_called == []

        err_done = threading.Event()
        errors: list[str] = []

        def failing() -> None:
            raise RuntimeError("boom")

        pool.submit(
            failing,
            on_error=lambda exc: (errors.append(str(exc)), err_done.set()),
        )
        assert err_done.wait(timeout=2.0)
        assert errors == ["boom"]
    finally:
        pool.shutdown(wait=True)


def test_models_round_trip_and_properties(tmp_path: Path) -> None:
    assert RepeatMode.OFF.value == "off"
    assert AudioQuality.BEST.value == "best"

    track = Track(
        video_id="abc",
        title="Song",
        artists=["One", "Two"],
        album="Alb",
        duration_sec=123,
        is_liked=True,
        is_explicit_download=True,
        local_path=tmp_path / "abc.opus",
    )
    assert track.artist_display == "One, Two"
    assert Track(video_id="x", title="No Artist").artist_display == "Unknown Artist"

    restored = Track.from_dict(track.to_dict())
    assert restored == track

    plain = Lyrics(plain_text="hello")
    assert plain.is_synced is False
    synced = Lyrics(synced_lines=[LyricLine(1.5, "line")], source="lrclib")
    assert synced.is_synced is True
