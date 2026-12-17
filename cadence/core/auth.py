"""Authentication, credential storage, cookie import, and ephemeral cookie files (zero GTK/Adw)."""

from __future__ import annotations

import atexit
import configparser
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from typing import Iterator, Protocol

from cadence.core.logging_utils import register_secret_for_redaction
from cadence.core.storage import ensure_secure_dir, ensure_secure_file

logger = logging.getLogger(__name__)

KEY_YTM_AUTH = "ytm_auth"
KEY_LISTENBRAINZ_TOKEN = "listenbrainz_token"
DEFAULT_ORIGIN = "https://music.youtube.com"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0"
)
REQUIRED_AUTH_COOKIES = ("SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID")
_SENSITIVE_COOKIE_NAMES = frozenset(
    {
        "SAPISID",
        "__Secure-3PAPISID",
        "__Secure-1PAPISID",
        "__Secure-3PSID",
        "__Secure-1PSID",
        "SID",
        "HSID",
        "SSID",
        "APISID",
        "LOGIN_INFO",
    }
)
_SECRET_SCHEMA_ID = "io.github.cadence_music.Cadence"

_EPHEMERAL_LOCK = threading.Lock()
_EPHEMERAL_PATHS: set[Path] = set()


def _register_cookie_secrets(cookie_map: dict[str, str], cookie_header: str = "") -> None:
    if cookie_header:
        register_secret_for_redaction(cookie_header)
    for name, value in cookie_map.items():
        if name in _SENSITIVE_COOKIE_NAMES or "SAPISID" in name or "SID" in name:
            register_secret_for_redaction(value)


def _parse_cookie_header(cookie_header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in cookie_header.split(";"):
        chunk = part.strip()
        if not chunk or "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            cookies[name] = value
    return cookies


def _is_ytm_cookie_domain(domain: str) -> bool:
    clean = domain.strip().lower().lstrip(".")
    return (
        clean == "youtube.com"
        or clean.endswith(".youtube.com")
        or clean == "google.com"
        or clean.endswith(".google.com")
    )


def _validate_required_cookies(cookie_map: dict[str, str]) -> None:
    if not any(cookie_map.get(name) for name in REQUIRED_AUTH_COOKIES):
        raise ValueError(
            "Missing required YouTube authentication cookie "
            "(expected SAPISID, __Secure-3PAPISID, or __Secure-1PAPISID)"
        )


def _build_credentials_from_records(
    records: list[tuple[str, str, bool, int, str, str]],
    origin: str = DEFAULT_ORIGIN,
    user_agent: str = DEFAULT_USER_AGENT,
) -> AuthCredentials:
    if not records:
        raise ValueError(
            "No YouTube or Google cookies found; missing SAPISID / __Secure-3PAPISID"
        )

    # Prefer youtube.com cookies over google.com when building the Cookie header.
    ordered_records = sorted(
        records,
        key=lambda r: (0 if "youtube.com" in r[0].lower() else 1, r[4]),
    )
    cookie_map: dict[str, str] = {}
    netscape_lines = ["# Netscape HTTP Cookie File"]

    for domain, path, is_secure, expiry, name, value in ordered_records:
        if not name:
            continue
        if "youtube.com" in domain.lower() or name not in cookie_map:
            cookie_map[name] = value
        include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
        secure_flag = "TRUE" if is_secure else "FALSE"
        safe_path = path or "/"
        netscape_lines.append(
            f"{domain}\t{include_subdomains}\t{safe_path}\t{secure_flag}\t{int(expiry)}\t{name}\t{value}"
        )

    _validate_required_cookies(cookie_map)
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookie_map.items())
    _register_cookie_secrets(cookie_map, cookie_header)

    return AuthCredentials(
        cookie_header=cookie_header,
        netscape_cookies="\n".join(netscape_lines) + "\n",
        origin=origin,
        user_agent=user_agent,
    )


@dataclass(slots=True)
class AuthCredentials:
    """Stored YouTube Music authentication credentials."""

    cookie_header: str
    netscape_cookies: str
    origin: str = DEFAULT_ORIGIN
    user_agent: str = DEFAULT_USER_AGENT

    def __post_init__(self) -> None:
        _register_cookie_secrets(_parse_cookie_header(self.cookie_header), self.cookie_header)

    def to_json(self) -> str:
        """Serialize credentials to a JSON string."""
        return json.dumps(
            {
                "cookie_header": self.cookie_header,
                "netscape_cookies": self.netscape_cookies,
                "origin": self.origin,
                "user_agent": self.user_agent,
            }
        )

    @classmethod
    def from_json(cls, raw: str) -> AuthCredentials:
        """Deserialize credentials from a JSON string."""
        data = json.loads(raw)
        return cls(
            cookie_header=str(data["cookie_header"]),
            netscape_cookies=str(data["netscape_cookies"]),
            origin=str(data.get("origin") or DEFAULT_ORIGIN),
            user_agent=str(data.get("user_agent") or DEFAULT_USER_AGENT),
        )


@dataclass(slots=True)
class BrowserProfile:
    """Detected local browser profile eligible for cookie import."""

    name: str
    browser_type: str
    profile_dir: Path
    is_flatpak: bool = False
    is_default: bool = False


class CredentialStore(Protocol):
    """Protocol for secret credential storage backends."""

    def get(self, key: str) -> str | None: ...

    def set(self, key: str, value: str) -> None: ...

    def delete(self, key: str) -> None: ...


class KeyringUnavailableError(RuntimeError):
    """Raised when the desktop Secret Service keyring cannot be accessed."""


class KeyringCredentialStore:
    """GNOME Keyring / libsecret credential backend (lazy GI import)."""

    def __init__(self, check_available: bool = True) -> None:
        try:
            import gi  # type: ignore[import-not-found]

            gi.require_version("Secret", "1")
            from gi.repository import GLib, Secret  # type: ignore[import-not-found]
        except Exception as exc:
            raise KeyringUnavailableError(f"libsecret unavailable: {exc}") from exc

        self._glib = GLib
        self._secret = Secret
        self._schema = Secret.Schema.new(
            _SECRET_SCHEMA_ID,
            Secret.SchemaFlags.NONE,
            {"key": Secret.SchemaAttributeType.STRING},
        )
        if check_available:
            try:
                Secret.Service.get_sync(Secret.ServiceFlags.NONE, None)
            except GLib.Error as exc:
                raise KeyringUnavailableError(
                    f"Secret Service daemon unavailable: {exc.message}"
                ) from exc

    def get(self, key: str) -> str | None:
        try:
            value = self._secret.password_lookup_sync(self._schema, {"key": key}, None)
        except self._glib.Error as exc:
            raise KeyringUnavailableError(f"Keyring lookup failed: {exc.message}") from exc
        if value:
            register_secret_for_redaction(value)
        return value

    def set(self, key: str, value: str) -> None:
        register_secret_for_redaction(value)
        try:
            ok = self._secret.password_store_sync(
                self._schema,
                {"key": key},
                self._secret.COLLECTION_DEFAULT,
                f"Cadence ({key})",
                value,
                None,
            )
        except self._glib.Error as exc:
            raise KeyringUnavailableError(f"Keyring store failed: {exc.message}") from exc
        if not ok:
            raise KeyringUnavailableError("Keyring refused to store credential")

    def delete(self, key: str) -> None:
        try:
            self._secret.password_clear_sync(self._schema, {"key": key}, None)
        except self._glib.Error as exc:
            raise KeyringUnavailableError(f"Keyring clear failed: {exc.message}") from exc


class FileCredentialStore:
    """Fallback JSON credential store with 0o700 directory and 0o600 atomic file writes."""

    def __init__(self, config_dir: Path) -> None:
        self.config_dir = ensure_secure_dir(Path(config_dir))
        self.file_path = self.config_dir / "credentials.json"
        self._lock = threading.Lock()

    def _read_all_locked(self) -> dict[str, str]:
        if not self.file_path.exists():
            return {}
        ensure_secure_file(self.file_path)
        raw = self.file_path.read_text(encoding="utf-8")
        if not raw.strip():
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items()}

    def _write_all_locked(self, data: dict[str, str]) -> None:
        ensure_secure_dir(self.config_dir)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".credentials-",
            suffix=".tmp",
            dir=str(self.config_dir),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.file_path)
            os.chmod(self.file_path, 0o600)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def get(self, key: str) -> str | None:
        with self._lock:
            value = self._read_all_locked().get(key)
        if value:
            register_secret_for_redaction(value)
        return value

    def set(self, key: str, value: str) -> None:
        register_secret_for_redaction(value)
        with self._lock:
            data = self._read_all_locked()
            data[key] = value
            self._write_all_locked(data)

    def delete(self, key: str) -> None:
        with self._lock:
            data = self._read_all_locked()
            if key in data:
                del data[key]
                self._write_all_locked(data)


def get_credential_store(config_dir: Path | None = None) -> CredentialStore:
    """Return GNOME Keyring store when available, else fallback FileCredentialStore."""
    try:
        return KeyringCredentialStore()
    except KeyringUnavailableError as exc:
        logger.warning(
            "GNOME Keyring unavailable (%s); falling back to 0600 file credential store",
            exc,
        )
        if config_dir is None:
            xdg_config = os.environ.get("XDG_CONFIG_HOME")
            base = Path(xdg_config) if xdg_config else Path.home() / ".config"
            config_dir = base / "cadence"
        return FileCredentialStore(config_dir)


def get_default_browser_desktop_id() -> str | None:
    """Return the user's default web browser .desktop ID (e.g., org.mozilla.firefox.desktop)."""
    try:
        proc = subprocess.run(
            ["xdg-settings", "get", "default-web-browser"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        out = proc.stdout.strip()
        if proc.returncode == 0 and out:
            return out
    except Exception:
        pass
    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio  # type: ignore[import-not-found]

        app_info = Gio.AppInfo.get_default_for_uri_scheme("https")
        if app_info is not None:
            return app_info.get_id()
    except Exception:
        pass
    return None


def _matches_default_browser(browser_type: str, label: str, desktop_id: str | None) -> bool:
    if not desktop_id:
        return False
    did = desktop_id.lower()
    lbl = label.lower()
    if "zen" in did:
        return "zen" in lbl
    if "librewolf" in did:
        return "librewolf" in lbl
    if "floorp" in did:
        return "floorp" in lbl
    if "firefox" in did:
        return browser_type == "firefox" and "firefox" in lbl
    if "brave" in did:
        return browser_type == "brave"
    if "vivaldi" in did:
        return browser_type == "vivaldi"
    if "edge" in did:
        return browser_type == "edge"
    if "chromium" in did:
        return browser_type == "chromium"
    if "chrome" in did:
        return browser_type == "chrome"
    return False


def _cookie_mtime(profile: BrowserProfile) -> float:
    candidates = (
        profile.profile_dir / "cookies.sqlite",
        profile.profile_dir / "Cookies",
        profile.profile_dir / "Network" / "Cookies",
    )
    for path in candidates:
        try:
            if path.is_file():
                return path.stat().st_mtime
        except OSError:
            continue
    return 0.0


def detect_browsers() -> list[BrowserProfile]:
    """Detect installed Firefox and Chromium-family browser profiles on Linux."""
    profiles: list[BrowserProfile] = []
    home = Path.home()
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    default_desktop_id = get_default_browser_desktop_id()

    firefox_roots = [
        (home / ".mozilla" / "firefox", False, "Firefox"),
        (home / ".var" / "app" / "org.mozilla.firefox" / ".mozilla" / "firefox", True, "Firefox (Flatpak)"),
        (home / ".zen", False, "Zen Browser"),
        (home / ".var" / "app" / "app.zen_browser.zen" / ".zen", True, "Zen Browser (Flatpak)"),
        (home / ".librewolf", False, "LibreWolf"),
        (home / ".floorp", False, "Floorp"),
    ]
    for root, is_flatpak, label in firefox_roots:
        if not root.is_dir():
            continue
        is_def = _matches_default_browser("firefox", label, default_desktop_id)
        seen_dirs: set[Path] = set()
        profiles_ini = root / "profiles.ini"
        if profiles_ini.is_file():
            cp = configparser.ConfigParser()
            try:
                cp.read(profiles_ini, encoding="utf-8")
                for section in cp.sections():
                    if not section.startswith("Profile"):
                        continue
                    rel_path = cp.get(section, "Path", fallback="")
                    if not rel_path:
                        continue
                    is_rel = cp.get(section, "IsRelative", fallback="1") == "1"
                    pdir = (root / rel_path) if is_rel else Path(rel_path)
                    if (pdir / "cookies.sqlite").is_file() and pdir not in seen_dirs:
                        seen_dirs.add(pdir)
                        pname = cp.get(section, "Name", fallback=pdir.name)
                        profiles.append(
                            BrowserProfile(
                                name=f"{label} — {pname}",
                                browser_type="firefox",
                                profile_dir=pdir,
                                is_flatpak=is_flatpak,
                                is_default=is_def,
                            )
                        )
            except Exception:
                pass
        for child in sorted(root.iterdir()):
            if child.is_dir() and child not in seen_dirs and (child / "cookies.sqlite").is_file():
                seen_dirs.add(child)
                profiles.append(
                    BrowserProfile(
                        name=f"{label} — {child.name}",
                        browser_type="firefox",
                        profile_dir=child,
                        is_flatpak=is_flatpak,
                        is_default=is_def,
                    )
                )

    chromium_roots = [
        (xdg_config / "google-chrome", "chrome", False, "Google Chrome"),
        (home / ".var" / "app" / "com.google.Chrome" / "config" / "google-chrome", "chrome", True, "Google Chrome (Flatpak)"),
        (xdg_config / "chromium", "chromium", False, "Chromium"),
        (home / ".var" / "app" / "org.chromium.Chromium" / "config" / "chromium", "chromium", True, "Chromium (Flatpak)"),
        (xdg_config / "BraveSoftware" / "Brave-Browser", "brave", False, "Brave"),
        (home / ".var" / "app" / "com.brave.Browser" / "config" / "BraveSoftware" / "Brave-Browser", "brave", True, "Brave (Flatpak)"),
        (xdg_config / "vivaldi", "vivaldi", False, "Vivaldi"),
        (xdg_config / "microsoft-edge", "edge", False, "Microsoft Edge"),
    ]
    for root, btype, is_flatpak, label in chromium_roots:
        if not root.is_dir():
            continue
        is_def = _matches_default_browser(btype, label, default_desktop_id)
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            if (child / "Cookies").is_file() or (child / "Network" / "Cookies").is_file():
                profiles.append(
                    BrowserProfile(
                        name=f"{label} — {child.name}",
                        browser_type=btype,
                        profile_dir=child,
                        is_flatpak=is_flatpak,
                        is_default=is_def,
                    )
                )

    # Sort user's default browser profiles first, then most recently active cookie store.
    profiles.sort(key=lambda p: (0 if p.is_default else 1, -_cookie_mtime(p)))
    return profiles


def auto_import_default_browser() -> tuple[AuthCredentials, str]:
    """Automatically import YouTube Music credentials from the user's default (or any detected) browser."""
    profiles = detect_browsers()
    if not profiles:
        raise RuntimeError(
            "No local browser profiles detected. Sign in at music.youtube.com in your browser, "
            "or use Manual Import below."
        )

    last_error: Exception | None = None
    for profile in profiles:
        try:
            if profile.browser_type == "firefox":
                creds = import_from_firefox(profile.profile_dir)
            else:
                creds = import_from_chromium(profile.profile_dir)
            return creds, profile.name
        except Exception as exc:
            last_error = exc
            continue

    raise RuntimeError(
        "No signed-in YouTube Music session found in your browser yet. "
        "Click 'Sign in with YouTube Music' to sign in via your default browser, "
        "wait a second, then click 'Connect Account' again."
        + (f" ({last_error})" if last_error else "")
    )


def import_from_firefox(profile_dir: Path) -> AuthCredentials:
    """Import YouTube Music cookies from a Firefox profile via 0o700 copy-on-read."""
    profile_path = Path(profile_dir)
    src_db = profile_path / "cookies.sqlite"
    if not src_db.is_file():
        raise FileNotFoundError(f"Firefox cookies.sqlite not found in {profile_path}")

    tmp_dir = Path(tempfile.mkdtemp(prefix="cadence-ff-cookies-"))
    os.chmod(tmp_dir, 0o700)
    conn: sqlite3.Connection | None = None
    try:
        dst_db = tmp_dir / "cookies.sqlite"
        shutil.copy2(src_db, dst_db)
        ensure_secure_file(dst_db)
        for suffix in ("-wal", "-shm"):
            sidecar = profile_path / f"cookies.sqlite{suffix}"
            if sidecar.is_file():
                dst_sidecar = tmp_dir / f"cookies.sqlite{suffix}"
                shutil.copy2(sidecar, dst_sidecar)
                ensure_secure_file(dst_sidecar)

        conn = sqlite3.connect(dst_db)
        rows = conn.execute(
            """
            SELECT host, path, isSecure, expiry, name, value
            FROM moz_cookies
            WHERE host LIKE '%youtube.com%' OR host LIKE '%google.com%'
            """
        ).fetchall()
        records = [
            (
                str(host),
                str(path or "/"),
                bool(is_secure),
                int(expiry or 0),
                str(name),
                str(value),
            )
            for host, path, is_secure, expiry, name, value in rows
            if _is_ytm_cookie_domain(str(host))
        ]
        return _build_credentials_from_records(records)
    finally:
        if conn is not None:
            conn.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)


class _SilentYDLLogger:
    """No-op logger compatible with yt_dlp.cookies.YDLLogger interface."""

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str, only_once: bool = False) -> None:
        pass

    def error(self, msg: str) -> None:
        pass

    def stdout(self, msg: str) -> None:
        pass

    def stderr(self, msg: str) -> None:
        pass

    def progress_bar(self) -> None:
        return None


def _infer_chromium_browser_type(profile_dir: Path) -> str:
    lowered = str(profile_dir).lower()
    if "brave" in lowered:
        return "brave"
    if "vivaldi" in lowered:
        return "vivaldi"
    if "edge" in lowered:
        return "edge"
    if "opera" in lowered:
        return "opera"
    if "chromium" in lowered:
        return "chromium"
    return "chrome"


def import_from_chromium(profile_dir: Path) -> AuthCredentials:
    """Import YouTube Music cookies from a Chromium-family profile via yt-dlp."""
    from yt_dlp.cookies import extract_cookies_from_browser

    profile_path = Path(profile_dir)
    browser_type = _infer_chromium_browser_type(profile_path)
    try:
        jar = extract_cookies_from_browser(
            browser_type,
            profile=str(profile_path),
            logger=_SilentYDLLogger(),
        )
    except Exception as exc:
        raise RuntimeError(
            f"Could not extract or decrypt cookies from {browser_type} profile "
            f"'{profile_path}': {exc}. Use Firefox import or paste raw headers instead."
        ) from exc

    records: list[tuple[str, str, bool, int, str, str]] = []
    for cookie in jar:
        if _is_ytm_cookie_domain(cookie.domain or ""):
            records.append(
                (
                    str(cookie.domain),
                    str(cookie.path or "/"),
                    bool(cookie.secure),
                    int(cookie.expires or 0),
                    str(cookie.name),
                    str(cookie.value or ""),
                )
            )
    return _build_credentials_from_records(records)


def import_from_netscape_file(path: Path) -> AuthCredentials:
    """Import YouTube Music cookies from a Netscape cookies.txt file."""
    content = Path(path).read_text(encoding="utf-8")
    records: list[tuple[str, str, bool, int, str, str]] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue

        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _include_sub, cookie_path, secure_str, expiry_str, name, value = parts[:7]
        if not _is_ytm_cookie_domain(domain):
            continue
        try:
            expiry = int(expiry_str)
        except ValueError:
            expiry = 0
        records.append(
            (
                domain.strip(),
                cookie_path.strip() or "/",
                secure_str.strip().upper() == "TRUE",
                expiry,
                name.strip(),
                value.strip(),
            )
        )
    return _build_credentials_from_records(records)


def parse_raw_headers(raw_text: str) -> AuthCredentials:
    """Parse pasted HTTP request headers or raw Cookie string into AuthCredentials."""
    text = raw_text.strip()
    if not text:
        raise ValueError("Empty headers/cookie input")

    cookie_header = ""
    origin = DEFAULT_ORIGIN
    user_agent = DEFAULT_USER_AGENT

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    parsed_headers = False
    for line in lines:
        if line.startswith(":"):
            continue
        if ":" in line:
            key, val = line.split(":", 1)
            key_lower = key.strip().lower()
            val = val.strip()
            if key_lower == "cookie":
                cookie_header = val
                parsed_headers = True
            elif key_lower == "origin" and val:
                origin = val
            elif key_lower == "user-agent" and val:
                user_agent = val

    if not cookie_header and not parsed_headers and "=" in text:
        cookie_header = text

    cookie_map = _parse_cookie_header(cookie_header)
    _validate_required_cookies(cookie_map)

    expiry = int(time.time()) + 365 * 86400
    records = [
        (".youtube.com", "/", True, expiry, name, value)
        for name, value in cookie_map.items()
    ]
    return _build_credentials_from_records(records, origin=origin, user_agent=user_agent)


def build_ytmusicapi_headers(
    creds: AuthCredentials,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build authenticated YouTube Music request headers with SAPISIDHASH."""
    cookie_map = _parse_cookie_header(creds.cookie_header)
    _register_cookie_secrets(cookie_map, creds.cookie_header)

    sapisid = ""
    for candidate in REQUIRED_AUTH_COOKIES:
        if cookie_map.get(candidate):
            sapisid = cookie_map[candidate]
            break
    if not sapisid:
        raise ValueError(
            "Cannot build SAPISIDHASH: missing SAPISID, __Secure-3PAPISID, and __Secure-1PAPISID"
        )

    ts = int(time.time()) if timestamp is None else int(timestamp)
    payload = f"{ts} {sapisid} {creds.origin}".encode("utf-8")
    digest = hashlib.sha1(payload).hexdigest()
    auth_header = f"SAPISIDHASH {ts}_{digest}"
    register_secret_for_redaction(auth_header)

    return {
        "Accept": "*/*",
        "Content-Type": "application/json",
        "Authorization": auth_header,
        "Cookie": creds.cookie_header,
        "Origin": creds.origin,
        "X-Origin": creds.origin,
        "X-Goog-AuthUser": "0",
        "User-Agent": creds.user_agent,
    }


def _get_ephemeral_cookie_dir() -> Path:
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime:
        candidate = Path(xdg_runtime) / "cadence"
        try:
            return ensure_secure_dir(candidate)
        except OSError:
            pass
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return ensure_secure_dir(Path(tempfile.gettempdir()) / f"cadence-cookies-{uid}")


def write_ephemeral_cookie_file(creds: AuthCredentials) -> Path:
    """Write a unique randomized 0o600 Netscape cookie file and register for cleanup."""
    cookie_dir = _get_ephemeral_cookie_dir()
    fd, raw_path = tempfile.mkstemp(
        prefix="cookies-",
        suffix=".txt",
        dir=str(cookie_dir),
    )
    path = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(creds.netscape_cookies)
        os.chmod(path, 0o600)
    except Exception:
        path.unlink(missing_ok=True)
        raise

    with _EPHEMERAL_LOCK:
        _EPHEMERAL_PATHS.add(path)
    return path


def cleanup_ephemeral_cookies() -> None:
    """Remove any leftover ephemeral cookie files tracked by this process."""
    with _EPHEMERAL_LOCK:
        paths = list(_EPHEMERAL_PATHS)
        _EPHEMERAL_PATHS.clear()
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


atexit.register(cleanup_ephemeral_cookies)


@contextmanager
def ephemeral_cookie_file(creds: AuthCredentials | None) -> Iterator[Path | None]:
    """Context manager creating a 0o600 ephemeral cookie file and unlinking on exit."""
    if creds is None:
        yield None
        return

    path = write_ephemeral_cookie_file(creds)
    try:
        yield path
    finally:
        with _EPHEMERAL_LOCK:
            _EPHEMERAL_PATHS.discard(path)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
