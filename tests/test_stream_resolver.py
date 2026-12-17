"""Unit tests for cadence.core.stream_resolver."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import stat
import threading
import time
from typing import Any

import pytest

from cadence.core.auth import parse_raw_headers
from cadence.core.models import AudioQuality, Track
from cadence.core.storage import Storage
from cadence.core.stream_resolver import (
    QUALITY_FORMAT_MAP,
    ResolvedStream,
    StreamResolver,
)

FORBIDDEN_GUI_MODULES = frozenset({"Gtk", "Adw", "Gdk", "Gsk", "Pango", "Graphene"})


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _make_track(video_id: str = "vid_123") -> Track:
    return Track(
        video_id=video_id,
        title=f"Title {video_id}",
        artists=["Artist One"],
        album="Album One",
        duration_sec=185,
    )


def test_stream_resolver_has_zero_gtk_imports() -> None:
    source_path = Path(__file__).resolve().parent.parent / "cadence" / "core" / "stream_resolver.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.update(node.module.split("."))
            for alias in node.names:
                imported.add(alias.name.split(".")[0])

    assert imported.isdisjoint(FORBIDDEN_GUI_MODULES)


def test_quality_format_map_covers_all_presets() -> None:
    for quality in AudioQuality:
        assert quality in QUALITY_FORMAT_MAP
        fmt = QUALITY_FORMAT_MAP[quality]
        assert isinstance(fmt, str)
        assert fmt.strip() != ""


def test_resolve_prefers_local_file_immediately(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        local_audio = storage.downloads_dir / "local_vid.opus"
        local_audio.write_bytes(b"opus-bytes")
        storage.save_downloaded_track(
            _make_track("local_vid"),
            local_audio,
            codec="opus",
            bitrate=160,
            explicit=True,
        )

        ydl_calls = 0

        def fail_factory(_opts: dict[str, Any]) -> Any:
            nonlocal ydl_calls
            ydl_calls += 1
            raise AssertionError("ydl_factory should not be called for local files")

        resolver = StreamResolver(storage=storage, ydl_factory=fail_factory)
        stream = resolver.resolve("local_vid", quality=AudioQuality.BEST)

        assert isinstance(stream, ResolvedStream)
        assert stream.video_id == "local_vid"
        assert stream.uri == local_audio.resolve().as_uri()
        assert stream.is_local is True
        assert stream.codec == "opus"
        assert stream.expires_at is None
        assert stream.http_headers == {}
        assert ydl_calls == 0

        # Even with force_refresh=True, an existing local file returns file:// immediately.
        stream_forced = resolver.resolve("local_vid", force_refresh=True)
        assert stream_forced.uri == local_audio.resolve().as_uri()
        assert ydl_calls == 0
    finally:
        storage.close()


def test_resolve_ttl_cache_force_refresh_invalidate_and_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        now = 1_700_000_000.0
        monkeypatch.setattr(time, "time", lambda: now)

        captured_opts: list[dict[str, Any]] = []
        call_counter = 0

        class FakeYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts
                captured_opts.append(opts)

            def __enter__(self) -> FakeYDL:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                nonlocal call_counter
                call_counter += 1
                assert download is False
                assert "vid1" in url
                return {
                    "url": f"https://stream.example/{call_counter}",
                    "acodec": "opus",
                    "abr": 160.4,
                    "http_headers": {
                        "User-Agent": "CadenceTestAgent/1.0",
                        "Accept": "*/*",
                    },
                }

        resolver = StreamResolver(storage=storage, ttl_sec=120, ydl_factory=FakeYDL)

        first = resolver.resolve("vid1", quality=AudioQuality.BEST)
        assert call_counter == 1
        assert first.uri == "https://stream.example/1"
        assert first.is_local is False
        assert first.codec == "opus"
        assert first.bitrate == 160
        assert first.expires_at == pytest.approx(now + 120.0)
        assert first.http_headers["User-Agent"] == "CadenceTestAgent/1.0"
        assert captured_opts[0]["format"] == QUALITY_FORMAT_MAP[AudioQuality.BEST]

        # Within TTL -> cache hit.
        now += 60.0
        second = resolver.resolve("vid1", quality=AudioQuality.BEST)
        assert call_counter == 1
        assert second == first

        # Different quality -> separate cache entry with its own format selector.
        low = resolver.resolve("vid1", quality=AudioQuality.LOW)
        assert call_counter == 2
        assert low.uri == "https://stream.example/2"
        assert captured_opts[1]["format"] == QUALITY_FORMAT_MAP[AudioQuality.LOW]

        # force_refresh=True bypasses cache.
        refreshed = resolver.resolve("vid1", quality=AudioQuality.BEST, force_refresh=True)
        assert call_counter == 3
        assert refreshed.uri == "https://stream.example/3"

        # invalidate(video_id) removes all cached quality variants for video_id.
        resolver.invalidate("vid1")
        after_invalidate = resolver.resolve("vid1", quality=AudioQuality.LOW)
        assert call_counter == 4
        assert after_invalidate.uri == "https://stream.example/4"

        # Advancing past TTL expires cached entry.
        now += 121.0
        expired = resolver.resolve("vid1", quality=AudioQuality.LOW)
        assert call_counter == 5
        assert expired.uri == "https://stream.example/5"
    finally:
        storage.close()


def test_resolve_ydl_opts_silent_logger_and_ephemeral_cookie_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        creds = parse_raw_headers(
            "Cookie: SAPISID=top_secret_sapisid_999; SID=top_secret_sid_888"
        )
        observed_cookie_paths: list[Path] = []
        observed_opts: list[dict[str, Any]] = []
        should_fail = False

        class InspectingYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts
                observed_opts.append(opts)

            def __enter__(self) -> InspectingYDL:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                assert self.opts["quiet"] is True
                assert self.opts["no_warnings"] is True
                ydl_logger = self.opts["logger"]
                assert ydl_logger is not None

                # Ensure yt-dlp logger never leaks secrets to stdout/stderr.
                ydl_logger.debug("Cookie: SAPISID=top_secret_sapisid_999")
                ydl_logger.warning("Authorization: SAPISIDHASH 123_secret")
                ydl_logger.error("SID=top_secret_sid_888")

                cookie_path = Path(self.opts["cookiefile"])
                observed_cookie_paths.append(cookie_path)
                assert cookie_path.is_file()
                assert cookie_path.parent == runtime_dir / "cadence"
                assert _mode(cookie_path.parent) == 0o700
                assert _mode(cookie_path) == 0o600
                assert "top_secret_sapisid_999" in cookie_path.read_text(encoding="utf-8")

                if should_fail:
                    raise RuntimeError("boom")

                return {
                    "requested_formats": [
                        {"vcodec": "avc1", "acodec": "none", "url": "https://video.example"},
                        {
                            "vcodec": "none",
                            "acodec": "mp4a.40.2",
                            "abr": 128,
                            "url": "https://audio.example/fallback",
                            "http_headers": {"User-Agent": "HeaderAgent/2.0"},
                        },
                    ]
                }

        resolver = StreamResolver(
            storage=storage,
            creds_provider=lambda: creds,
            ydl_factory=InspectingYDL,
        )

        resolved = resolver.resolve("vid_secret")
        assert resolved.uri == "https://audio.example/fallback"
        assert resolved.codec == "mp4a.40.2"
        assert resolved.bitrate == 128
        assert resolved.http_headers == {"User-Agent": "HeaderAgent/2.0"}

        assert len(observed_cookie_paths) == 1
        assert not observed_cookie_paths[0].exists()

        # Ephemeral cookie must also be cleaned up when extract_info raises.
        should_fail = True
        with pytest.raises(RuntimeError, match="boom"):
            resolver.resolve("vid_fail")
        assert len(observed_cookie_paths) == 2
        assert not observed_cookie_paths[1].exists()

        out_fd = capfd.readouterr()
        combined = out_fd.out + out_fd.err
        assert "top_secret_sapisid_999" not in combined
        assert "top_secret_sid_888" not in combined
        assert "SAPISIDHASH" not in combined

        # Fallback to cookie_file_provider when creds_provider is absent.
        provided_cookie = tmp_path / "external_cookies.txt"
        provided_cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        seen_cookiefile: list[str] = []

        class SimpleYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                seen_cookiefile.append(str(opts.get("cookiefile")))

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                return {"url": "https://audio.example/ok", "acodec": "opus", "abr": 128}

        resolver_cookie_provider = StreamResolver(
            storage=storage,
            cookie_file_provider=lambda: provided_cookie,
            ydl_factory=SimpleYDL,
        )
        res2 = resolver_cookie_provider.resolve("vid_ext")
        assert res2.uri == "https://audio.example/ok"
        assert seen_cookiefile == [str(provided_cookie)]
        assert provided_cookie.exists()
    finally:
        storage.close()


def test_resolve_raises_when_no_playable_audio_url(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        class EmptyYDL:
            def __init__(self, _opts: dict[str, Any]) -> None:
                pass

            def extract_info(self, _url: str, download: bool = False) -> dict[str, Any]:
                return {"id": "vid_empty"}

        resolver = StreamResolver(storage=storage, ydl_factory=EmptyYDL)
        with pytest.raises(RuntimeError, match="No playable audio stream"):
            resolver.resolve("vid_empty")
    finally:
        storage.close()


def test_download_track_atomic_permissions_progress_and_cookies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

    old_umask = os.umask(0o000)
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        creds = parse_raw_headers("SAPISID=dl_secret_sapisid_555")
        observed_cookies: list[Path] = []
        progress_values: list[float] = []

        class DownloadingYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def __enter__(self) -> DownloadingYDL:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                assert download is True
                assert self.opts["quiet"] is True
                assert self.opts["no_warnings"] is True
                assert self.opts["logger"] is not None

                cookie_path = Path(self.opts["cookiefile"])
                observed_cookies.append(cookie_path)
                assert cookie_path.is_file()
                assert _mode(cookie_path) == 0o600

                outtmpl = str(self.opts["outtmpl"])
                target = Path(outtmpl.replace("%(ext)s", "opus"))
                assert target.parent == storage.data_dir / "downloads"
                target.write_bytes(b"audio-payload-123456")
                os.chmod(target, 0o644)

                for hook in self.opts.get("progress_hooks", []):
                    hook({"status": "downloading", "downloaded_bytes": 10, "total_bytes": 20})
                    hook({"status": "finished", "filename": str(target)})

                return {
                    "ext": "opus",
                    "acodec": "opus",
                    "abr": 158.7,
                    "requested_downloads": [{"filepath": str(target)}],
                }

        resolver = StreamResolver(
            storage=storage,
            creds_provider=lambda: creds,
            ydl_factory=DownloadingYDL,
        )
        track = _make_track("dl_vid_1")
        final_path = resolver.download_track(
            track,
            quality=AudioQuality.HIGH,
            explicit=True,
            on_progress=progress_values.append,
        )

        expected_path = storage.data_dir / "downloads" / "dl_vid_1.opus"
        assert final_path == expected_path
        assert final_path.is_file()
        assert final_path.read_bytes() == b"audio-payload-123456"
        assert _mode(final_path) == 0o600
        assert list((storage.data_dir / "downloads").iterdir()) == [expected_path]

        assert progress_values[0] == pytest.approx(0.5)
        assert progress_values[-1] == pytest.approx(1.0)
        assert len(observed_cookies) == 1
        assert not observed_cookies[0].exists()

        assert storage.get_local_audio_path("dl_vid_1") == expected_path
        downloads = storage.list_downloads(explicit_only=True)
        assert [t.video_id for t in downloads] == ["dl_vid_1"]
    finally:
        storage.close()
        os.umask(old_umask)


def test_download_track_serializes_concurrent_same_video_id_and_cleans_on_failure(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        active_lock = threading.Lock()
        active_for_same = 0
        max_concurrent_for_same = 0
        download_calls = 0

        class ConcurrentYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                nonlocal active_for_same, max_concurrent_for_same, download_calls
                assert download is True
                if "same_vid" in url:
                    with active_lock:
                        download_calls += 1
                        active_for_same += 1
                        max_concurrent_for_same = max(max_concurrent_for_same, active_for_same)
                    try:
                        time.sleep(0.08)
                        target = Path(str(self.opts["outtmpl"]).replace("%(ext)s", "m4a"))
                        target.write_bytes(b"m4a-data")
                        return {
                            "ext": "m4a",
                            "acodec": "mp4a.40.2",
                            "abr": 128,
                            "requested_downloads": [{"filepath": str(target)}],
                        }
                    finally:
                        with active_lock:
                            active_for_same -= 1
                raise RuntimeError("simulated download failure")

        resolver = StreamResolver(storage=storage, ydl_factory=ConcurrentYDL)
        track = _make_track("same_vid")

        results: list[Path] = []
        errors: list[Exception] = []

        def worker(explicit_flag: bool) -> None:
            try:
                results.append(resolver.download_track(track, explicit=explicit_flag))
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker, args=(False,))
        t2 = threading.Thread(target=worker, args=(True,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert errors == []
        assert len(results) == 2
        assert max_concurrent_for_same == 1
        assert download_calls == 1
        assert results[0] == results[1]
        assert _mode(results[0]) == 0o600
        # Second caller passed explicit=True, promoting the auto-cached entry.
        assert [t.video_id for t in storage.list_downloads(explicit_only=True)] == ["same_vid"]

        # Failed download must leave no temp files in downloads/.
        with pytest.raises(RuntimeError, match="simulated download failure"):
            resolver.download_track(_make_track("fail_vid"))

        leftovers = [p for p in (storage.data_dir / "downloads").iterdir() if "fail_vid" in p.name]
        assert leftovers == []
    finally:
        storage.close()


def test_different_video_ids_download_in_parallel_and_invalid_id_rejected(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        barrier = threading.Barrier(2, timeout=2.0)

        class ParallelYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                assert download is True
                # Both distinct video IDs must enter concurrently without deadlocking.
                barrier.wait()
                target = Path(str(self.opts["outtmpl"]).replace("%(ext)s", "opus"))
                target.write_bytes(url.encode("utf-8"))
                return {
                    "ext": "opus",
                    "acodec": "opus",
                    "abr": 160,
                    "requested_downloads": [{"filepath": str(target)}],
                }

        resolver = StreamResolver(storage=storage, ydl_factory=ParallelYDL)
        errors: list[Exception] = []
        paths: list[Path] = []

        def worker(vid: str) -> None:
            try:
                paths.append(resolver.download_track(_make_track(vid), explicit=False))
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker, args=("vid_a",))
        t2 = threading.Thread(target=worker, args=("vid_b",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert errors == []
        assert len(paths) == 2
        assert storage.list_downloads(explicit_only=True) == []
        assert {t.video_id for t in storage.list_downloads(explicit_only=False)} == {
            "vid_a",
            "vid_b",
        }

        with pytest.raises(ValueError, match="Invalid video_id"):
            resolver.resolve("../escape")
        with pytest.raises(ValueError, match="Invalid video_id"):
            resolver.download_track(_make_track("bad/id"))
    finally:
        storage.close()


def test_concurrent_distinct_downloads_bounded_recent_meta(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        class FastYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                assert download is True
                target = Path(str(self.opts["outtmpl"]).replace("%(ext)s", "opus"))
                target.write_bytes(b"ok")
                return {
                    "ext": "opus",
                    "acodec": "opus",
                    "abr": 160,
                    "requested_downloads": [{"filepath": str(target)}],
                }

        resolver = StreamResolver(storage=storage, ydl_factory=FastYDL)
        # Pre-seed close to the 256-entry eviction boundary, then race across threads.
        total_tracks = 280
        errors: list[Exception] = []

        def worker(start_idx: int, end_idx: int) -> None:
            try:
                for idx in range(start_idx, end_idx):
                    vid = f"bulk_vid_{idx}"
                    track = _make_track(vid)
                    resolver.download_track(track, explicit=False)
                    # Also exercise the promotion read path under concurrency.
                    resolver.download_track(track, explicit=True)
            except Exception as exc:
                errors.append(exc)

        num_threads = 8
        chunk = total_tracks // num_threads
        threads = [
            threading.Thread(
                target=worker,
                args=(i * chunk, (i + 1) * chunk if i < num_threads - 1 else total_tracks),
            )
            for i in range(num_threads)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        assert errors == []
        assert len(resolver._recent_download_meta) == 256
        assert len(storage.list_downloads(explicit_only=True)) == total_tracks
    finally:
        storage.close()


def test_signed_in_extract_falls_back_to_public_and_enters_cooldown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        creds = parse_raw_headers("Cookie: SAPISID=secret_sapisid; SID=secret_sid")
        calls: list[bool] = []
        observed_cookie_paths: list[Path] = []

        class DownloadError(Exception):
            pass

        class FallbackYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                has_cookie = "cookiefile" in self.opts
                calls.append(has_cookie)
                if has_cookie:
                    cp = Path(self.opts["cookiefile"])
                    observed_cookie_paths.append(cp)
                    assert cp.is_file()
                    raise DownloadError(
                        "ERROR: [youtube] Requested format is not available. Use --list-formats"
                    )
                return {
                    "url": "https://public.example/audio.webm",
                    "acodec": "opus",
                    "abr": 128,
                }

        resolver = StreamResolver(
            storage=storage,
            creds_provider=lambda: creds,
            ydl_factory=FallbackYDL,
        )

        # First track: tries cookies -> DownloadError -> falls back to public -> enters cooldown
        first = resolver.resolve("vid_auth_1")
        assert first.uri == "https://public.example/audio.webm"
        assert calls == [True, False]
        assert len(observed_cookie_paths) == 1
        assert not observed_cookie_paths[0].exists()

        # Second track during cooldown: skips cookies immediately
        second = resolver.resolve("vid_auth_2")
        assert second.uri == "https://public.example/audio.webm"
        assert calls == [True, False, False]
    finally:
        storage.close()


def test_cooldown_retries_with_cookies_when_public_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        creds = parse_raw_headers("Cookie: SAPISID=secret_sapisid; SID=secret_sid")
        calls: list[bool] = []

        class DownloadError(Exception):
            pass

        class AgeRestrictedYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                has_cookie = "cookiefile" in self.opts
                calls.append(has_cookie)
                if not has_cookie:
                    raise DownloadError("Sign in to confirm your age")
                return {
                    "url": "https://authed.example/audio.webm",
                    "acodec": "opus",
                    "abr": 160,
                }

        resolver = StreamResolver(
            storage=storage,
            creds_provider=lambda: creds,
            ydl_factory=AgeRestrictedYDL,
        )
        resolver._auth_extract_cooldown_until = time.monotonic() + 300.0
        resolver._last_creds_key = creds.cookie_header

        resolved = resolver.resolve("vid_age")
        assert resolved.uri == "https://authed.example/audio.webm"
        assert calls == [False, True]
        assert resolver._auth_extract_cooldown_until == 0.0
    finally:
        storage.close()


def test_invalidate_switches_next_resolve_to_fallback_format(tmp_path: Path) -> None:
    from cadence.core.stream_resolver import FALLBACK_FORMAT_MAP

    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        seen_formats: list[str] = []

        class FormatInspectingYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts
                seen_formats.append(str(opts["format"]))

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                return {
                    "url": f"https://stream.example/{len(seen_formats)}",
                    "acodec": "opus",
                    "abr": 128,
                }

        resolver = StreamResolver(storage=storage, ydl_factory=FormatInspectingYDL)
        resolver.resolve("vid_403", quality=AudioQuality.BEST)
        assert seen_formats[0] == QUALITY_FORMAT_MAP[AudioQuality.BEST]

        resolver.invalidate("vid_403")
        resolver.resolve("vid_403", quality=AudioQuality.BEST, force_refresh=True)
        assert seen_formats[1] == FALLBACK_FORMAT_MAP[AudioQuality.BEST]
    finally:
        storage.close()


def test_signed_in_download_falls_back_to_public(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        creds = parse_raw_headers("Cookie: SAPISID=secret_sapisid; SID=secret_sid")
        calls: list[bool] = []

        class DownloadError(Exception):
            pass

        class FallbackDownloadYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                assert download is True
                has_cookie = "cookiefile" in self.opts
                calls.append(has_cookie)
                if has_cookie:
                    raise DownloadError("Requested format is not available")
                target = Path(str(self.opts["outtmpl"]).replace("%(ext)s", "opus"))
                target.write_bytes(b"audio-bytes")
                return {
                    "ext": "opus",
                    "acodec": "opus",
                    "abr": 128,
                    "requested_downloads": [{"filepath": str(target)}],
                }

        resolver = StreamResolver(
            storage=storage,
            creds_provider=lambda: creds,
            ydl_factory=FallbackDownloadYDL,
        )
        out = resolver.download_track(_make_track("vid_dl_fb"), explicit=True)
        assert out.is_file()
        assert calls == [True, False]
    finally:
        storage.close()
