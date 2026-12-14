"""Unit tests for cadence.core.auth and cadence.core.logging_utils."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import sqlite3
import stat
from types import SimpleNamespace

import pytest

from cadence.core.auth import (
    AuthCredentials,
    FileCredentialStore,
    KEY_LISTENBRAINZ_TOKEN,
    KEY_YTM_AUTH,
    KeyringUnavailableError,
    build_ytmusicapi_headers,
    cleanup_ephemeral_cookies,
    detect_browsers,
    ephemeral_cookie_file,
    get_credential_store,
    import_from_chromium,
    import_from_firefox,
    import_from_netscape_file,
    parse_raw_headers,
    write_ephemeral_cookie_file,
)
from cadence.core.logging_utils import (
    SecretRedactingFilter,
    configure_logging,
    redact_secrets,
    register_secret_for_redaction,
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_parse_raw_headers_and_sapisidhash() -> None:
    raw = (
        "Host: music.youtube.com\n"
        "User-Agent: CustomAgent/1.0\n"
        "Origin: https://music.youtube.com\n"
        "Cookie: PREF=tz=UTC; SAPISID=test_sapisid_value_12345; SID=test_sid_value_67890\n"
    )
    creds = parse_raw_headers(raw)
    assert creds.user_agent == "CustomAgent/1.0"
    assert "SAPISID=test_sapisid_value_12345" in creds.cookie_header
    assert ".youtube.com" in creds.netscape_cookies

    headers = build_ytmusicapi_headers(creds, timestamp=1700000000)
    expected_digest = hashlib.sha1(
        b"1700000000 test_sapisid_value_12345 https://music.youtube.com"
    ).hexdigest()
    assert headers["Authorization"] == f"SAPISIDHASH 1700000000_{expected_digest}"
    assert headers["X-Goog-AuthUser"] == "0"
    assert headers["Origin"] == "https://music.youtube.com"
    assert headers["X-Origin"] == "https://music.youtube.com"
    assert headers["User-Agent"] == "CustomAgent/1.0"


def test_sapisidhash_fallback_to_secure_3papisid_and_1papisid() -> None:
    creds_3p = parse_raw_headers("Cookie: __Secure-3PAPISID=fallback_3p_secret; SID=sid12345")
    headers_3p = build_ytmusicapi_headers(creds_3p, timestamp=1700000100)
    digest_3p = hashlib.sha1(
        b"1700000100 fallback_3p_secret https://music.youtube.com"
    ).hexdigest()
    assert headers_3p["Authorization"] == f"SAPISIDHASH 1700000100_{digest_3p}"

    creds_1p = parse_raw_headers("__Secure-1PAPISID=fallback_1p_secret; SID=sid12345")
    headers_1p = build_ytmusicapi_headers(creds_1p, timestamp=1700000200)
    digest_1p = hashlib.sha1(
        b"1700000200 fallback_1p_secret https://music.youtube.com"
    ).hexdigest()
    assert headers_1p["Authorization"] == f"SAPISIDHASH 1700000200_{digest_1p}"


def test_all_importers_validate_required_cookies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="SAPISID"):
        parse_raw_headers("Cookie: PREF=f6=400; YSC=abc123")

    netscape_bad = tmp_path / "bad_cookies.txt"
    netscape_bad.write_text(
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t1800000000\tPREF\tf6=400\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="SAPISID"):
        import_from_netscape_file(netscape_bad)

    ff_dir = tmp_path / "ff_bad"
    ff_dir.mkdir()
    conn = sqlite3.connect(ff_dir / "cookies.sqlite")
    conn.execute(
        "CREATE TABLE moz_cookies (host TEXT, path TEXT, isSecure INTEGER, expiry INTEGER, name TEXT, value TEXT)"
    )
    conn.execute(
        "INSERT INTO moz_cookies VALUES ('.youtube.com', '/', 1, 1800000000, 'PREF', 'f6=400')"
    )
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="SAPISID"):
        import_from_firefox(ff_dir)

    chromium_dir = tmp_path / "chrome" / "Default"
    chromium_dir.mkdir(parents=True)
    fake_jar = [
        SimpleNamespace(
            domain=".youtube.com",
            path="/",
            secure=True,
            expires=1800000000,
            name="PREF",
            value="f6=400",
        )
    ]
    monkeypatch.setattr(
        "yt_dlp.cookies.extract_cookies_from_browser",
        lambda *args, **kwargs: fake_jar,
    )
    with pytest.raises(ValueError, match="SAPISID"):
        import_from_chromium(chromium_dir)


def test_import_from_firefox_wal_locked_copy_on_read(tmp_path: Path) -> None:
    ff_dir = tmp_path / "ff_profile"
    ff_dir.mkdir()
    db_path = ff_dir / "cookies.sqlite"

    # Keep an active WAL connection with uncommitted checkpoint so -wal/-shm are required.
    live_conn = sqlite3.connect(db_path)
    try:
        live_conn.execute("PRAGMA journal_mode=WAL;")
        live_conn.execute(
            "CREATE TABLE moz_cookies (host TEXT, path TEXT, isSecure INTEGER, expiry INTEGER, name TEXT, value TEXT)"
        )
        live_conn.execute(
            "INSERT INTO moz_cookies VALUES ('.youtube.com', '/', 1, 1893456000, 'SAPISID', 'ff_wal_sapisid_secret')"
        )
        live_conn.execute(
            "INSERT INTO moz_cookies VALUES ('.youtube.com', '/', 1, 1893456000, 'SID', 'ff_wal_sid_secret')"
        )
        live_conn.execute(
            "INSERT INTO moz_cookies VALUES ('.example.com', '/', 0, 1893456000, 'OTHER', 'ignore_me')"
        )
        live_conn.commit()

        assert Path(f"{db_path}-wal").exists()
        creds = import_from_firefox(ff_dir)
        assert "SAPISID=ff_wal_sapisid_secret" in creds.cookie_header
        assert "SID=ff_wal_sid_secret" in creds.cookie_header
        assert "ignore_me" not in creds.cookie_header
        assert "SAPISID\tff_wal_sapisid_secret" in creds.netscape_cookies
    finally:
        live_conn.close()


def test_import_from_netscape_file_and_chromium_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookies_txt = tmp_path / "cookies.txt"
    cookies_txt.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1893456000\t__Secure-3PAPISID\tnetscape_3p_secret\n"
        ".example.org\tTRUE\t/\tFALSE\t1893456000\tTRACK\tignored\n",
        encoding="utf-8",
    )
    creds = import_from_netscape_file(cookies_txt)
    assert "__Secure-3PAPISID=netscape_3p_secret" in creds.cookie_header
    assert "ignored" not in creds.cookie_header

    chromium_dir = tmp_path / "Brave-Browser" / "Default"
    chromium_dir.mkdir(parents=True)
    fake_jar = [
        SimpleNamespace(
            domain=".youtube.com",
            path="/",
            secure=True,
            expires=1893456000,
            name="SAPISID",
            value="brave_sapisid_secret",
        )
    ]
    called: list[str] = []

    def fake_extract(browser_name: str, profile: str | None = None, logger=None):
        called.append(browser_name)
        assert profile == str(chromium_dir)
        assert logger is not None
        logger.info("Extracting cookies")
        logger.debug("Debug message")
        logger.warning("Warning message", only_once=True)
        logger.error("Error message")
        assert logger.progress_bar() is None
        return fake_jar

    monkeypatch.setattr("yt_dlp.cookies.extract_cookies_from_browser", fake_extract)
    chrome_creds = import_from_chromium(chromium_dir)
    assert called == ["brave"]
    assert "SAPISID=brave_sapisid_secret" in chrome_creds.cookie_header


def test_file_credential_store_permissions_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_umask = os.umask(0o000)
    try:
        config_dir = tmp_path / "cfg"
        store = FileCredentialStore(config_dir)
        assert _mode(config_dir) == 0o700

        creds = parse_raw_headers("SAPISID=store_secret_12345; SID=store_sid_67890")
        store.set(KEY_YTM_AUTH, creds.to_json())
        store.set(KEY_LISTENBRAINZ_TOKEN, "lb_token_abcdef")

        assert _mode(store.file_path) == 0o600
        loaded = AuthCredentials.from_json(store.get(KEY_YTM_AUTH) or "")
        assert loaded.cookie_header == creds.cookie_header
        assert store.get(KEY_LISTENBRAINZ_TOKEN) == "lb_token_abcdef"

        store.delete(KEY_LISTENBRAINZ_TOKEN)
        assert store.get(KEY_LISTENBRAINZ_TOKEN) is None

        # Simulate KeyringUnavailableError -> fallback to FileCredentialStore.
        def raise_unavailable():
            raise KeyringUnavailableError("no dbus")

        monkeypatch.setattr("cadence.core.auth.KeyringCredentialStore", raise_unavailable)
        fallback = get_credential_store(config_dir=tmp_path / "fallback_cfg")
        assert isinstance(fallback, FileCredentialStore)
        assert _mode(fallback.config_dir) == 0o700
    finally:
        os.umask(old_umask)


def test_ephemeral_cookie_file_permissions_and_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_dir = tmp_path / "xdg_runtime"
    runtime_dir.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

    creds = parse_raw_headers("SAPISID=ephemeral_secret_12345")
    with ephemeral_cookie_file(creds) as path_a:
        assert path_a is not None
        assert path_a.exists()
        assert _mode(path_a.parent) == 0o700
        assert _mode(path_a) == 0o600

        # Concurrent second cookie file must get a distinct randomized filename.
        with ephemeral_cookie_file(creds) as path_b:
            assert path_b is not None
            assert path_b != path_a
            assert path_b.exists()
            assert _mode(path_b) == 0o600
        assert not path_b.exists()
    assert not path_a.exists()

    # Manual write + process-exit cleanup helper.
    leaked = write_ephemeral_cookie_file(creds)
    assert leaked.exists()
    assert _mode(leaked) == 0o600
    cleanup_ephemeral_cookies()
    assert not leaked.exists()

    with ephemeral_cookie_file(None) as none_path:
        assert none_path is None


def test_detect_browsers_reads_mock_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))

    ff_profile = tmp_path / ".mozilla" / "firefox" / "abcd.default-release"
    ff_profile.mkdir(parents=True)
    (ff_profile / "cookies.sqlite").write_bytes(b"")
    (tmp_path / ".mozilla" / "firefox" / "profiles.ini").write_text(
        "[Profile0]\nName=default-release\nIsRelative=1\nPath=abcd.default-release\n",
        encoding="utf-8",
    )

    chrome_profile = tmp_path / ".config" / "google-chrome" / "Default"
    chrome_profile.mkdir(parents=True)
    (chrome_profile / "Cookies").write_bytes(b"")

    found = detect_browsers()
    types = {(p.browser_type, p.profile_dir) for p in found}
    assert ("firefox", ff_profile) in types
    assert ("chrome", chrome_profile) in types


def test_secret_redacting_filter_with_percent_encoded_values_and_args() -> None:
    register_secret_for_redaction("short")  # < 6 chars ignored
    register_secret_for_redaction("my_registered_secret_value%3D123")

    assert "short" in redact_secrets("short token")
    assert "[REDACTED]" in redact_secrets("leak my_registered_secret_value%3D123 here")
    assert redact_secrets("SAPISIDHASH 123_abcd") == "SAPISIDHASH [REDACTED]"
    auth_redacted = redact_secrets("Authorization: SAPISIDHASH 123_abcd")
    assert "123_abcd" not in auth_redacted and "[REDACTED]" in auth_redacted

    log_filter = SecretRedactingFilter()
    record = logging.LogRecord(
        name="cadence.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Cookie: %s; token=%s",
        args=("SAPISID=abc%3Ddef; SID=xyz%3D999", "my_registered_secret_value%3D123"),
        exc_info=None,
    )
    record.exc_text = "Traceback: Cookie: SAPISID=secret_in_exc\nAuthorization: Bearer tok12345"

    assert log_filter.filter(record) is True
    assert record.args is None
    assert "abc%3Ddef" not in str(record.msg)
    assert "xyz%3D999" not in str(record.msg)
    assert "my_registered_secret_value%3D123" not in str(record.msg)
    assert "secret_in_exc" not in (record.exc_text or "")
    assert "tok12345" not in (record.exc_text or "")

    # Formatting after filter must never crash even with %3D in message.
    formatter = logging.Formatter("%(levelname)s %(message)s")
    formatted = formatter.format(record)
    assert "[REDACTED]" in formatted

    configured = configure_logging(logging.DEBUG)
    assert any(isinstance(f, SecretRedactingFilter) for f in configured.filters)
