# Cadence — Native GNOME YouTube Music Client Design

**Date:** 2026-12-14  
**App Name:** Cadence  
**Working App ID:** `io.github.cadence_music.Cadence` *(agent call; user may adjust before release)*  
**License:** GPL-3.0-or-later *(agent call; standard for GNOME/GTK4 apps)*  
**Project Size:** Full project

---

## 1. Intent & Why

The user wants a lightweight, truly native Linux/GNOME desktop client for YouTube Music—initially for personal daily listening with a YouTube Music Premium subscription on Fedora (GNOME/Wayland), and designed cleanly enough to release as an open-source project for the broader GNOME/Linux community.

Existing options are mostly heavy Electron/Chromium web wrappers (high RAM usage, non-native Wayland/GTK behavior, poor desktop integration). Cadence aims to feel like a first-class GNOME Circle app: fast startup, low memory footprint (~50–80 MB), native GTK4/Libadwaita UI, native GStreamer audio playback, and deep GNOME desktop integration.

---

## 2. Goals, Non-Goals & Anti-Goals

### Goals
- **Lightweight & Native:** Native GTK4 + Libadwaita UI following GNOME HIG, native Wayland support, native GStreamer audio pipeline, zero Electron/WebKit runtime overhead.
- **Full Authenticated YouTube Music Experience:** Browse Home feed, Explore (Charts, Moods & Genres, New Releases), Search (songs, albums, artists, playlists), Library (Liked Songs, Playlists, Albums, Artists, History), Queue management, Radio/Autoplay, and Library write actions (like/unlike, create/edit/delete playlists, add/remove tracks, save/remove albums & playlists, subscribe/unsubscribe artists).
- **Smooth Audio Playback:** Quality selector (including Premium 256kbps AAC / high-bitrate Opus), next-track URL pre-fetching + GStreamer gapless transitions, automatic YTM playback history reporting (default on, toggleable), session restore across restarts, MPRIS2 desktop controls (media keys, GNOME Shell panel, lock screen), and background playback when the window is closed.
- **BitChord-Inspired + Native GNOME Polish:** Native Libadwaita foundations enhanced with dynamic album-art color extraction, translucent/frosted player & header bars, optional OLED True Black mode, blurred ambient artwork backdrops in Now Playing/Lyrics, and fluid Apple-Music/BitChord-style synced lyrics.
- **Offline & Caching:** App-managed SQLite index + XDG data storage for explicit downloads and optional auto-caching of recently played tracks with a configurable disk quota.
- **Lyrics & Scrobbling:** Static lyrics (YouTube Music) + synced time-coded lyrics (LRCLIB), and ListenBrainz scrobbling.
- **Open-Source & Distributable:** Standard Meson + Flatpak manifest (Flathub-ready) plus an effortless local Fedora dev runner.

### Non-Goals
- **No Ad-Bypass / Paywall Circumvention:** Cadence will not implement ad-blocking, ad-stripping, or paywall-bypass mechanisms for free accounts. It authenticates with the user's own YouTube Music account; Premium accounts naturally receive ad-free, high-bitrate streams.
- **No Cross-Platform (Windows/macOS) Support in v1:** Strictly GNOME/Linux-first.
- **No Video Playback:** Audio-only music client.
- **No Last.fm or Discord Rich Presence in v1:** ListenBrainz only for v1.
- **No Multi-Account / Brand Account Switcher in v1:** Single default Google account (`authuser=0`) only; Brand Account/multi-account picker deferred to v2.
- **No Uploaded Music Library in v1:** YouTube Music user-uploaded songs (`get_library_upload_*`) deferred to v2.

### Anti-Goals
- Pulling in WebKitGTK or Electron (defeats the lightweight native goal).
- Blocking the GTK main thread during network, `yt-dlp`, or disk I/O (must never stutter or freeze).
- Storing raw auth cookies or ListenBrainz tokens in plaintext config files when GNOME Keyring is available.

---

## 3. Constraints

- **Target Environment:** Fedora Linux (GNOME / Wayland) and general Linux desktops via Flatpak (GNOME Runtime).
- **Local Toolchain Verified:** Python 3.15.2, PyGObject (`Gtk 4.0`, `Adw 1`, `Gst 1.0`), Meson, Ninja, pip. (`flatpak-builder` is not currently installed locally, so local development runs via a `--system-site-packages` venv + Meson, while the Flatpak manifest is maintained in-repo for CI/Flathub builds.)
- **Unofficial Upstream API:** YouTube Music has no official public streaming API. Cadence relies on `ytmusicapi` (catalog/library/mutations) and `yt-dlp` (audio stream resolution & downloading). Both must be isolated behind clean service adapters so upstream YouTube changes only require updating dependencies or the adapter layer.
- **Flatpak Sandbox Awareness:** One-click browser cookie import must gracefully handle sandbox restrictions (e.g., if running inside Flatpak without browser profile access, guide the user to the manual cookie/header paste or file picker via XDG FileChooser portal).

---

## 4. Architectural Approaches Considered

### Approach 1 (Selected): Modular Single-Process App + Worker Thread Pool
- **Design:** Clean three-layer package structure:
  - `cadence/core/` — Pure Python, zero GTK imports, 100% unit-testable headlessly (auth, `ytmusicapi` adapter, `yt-dlp` resolver, SQLite cache/download manager, LRCLIB lyrics client, ListenBrainz client, queue/playback state model).
  - `cadence/audio/` — GStreamer `playbin3` playback engine + MPRIS2 D-Bus service.
  - `cadence/ui/` — GTK4/Libadwaita views, dialogs, and custom widgets.
- **Concurrency:** All blocking I/O (`ytmusicapi`, `yt-dlp`, HTTP, SQLite writes, downloads) runs in a managed `ThreadPoolExecutor`, marshaling results to the GTK main loop via `GLib.idle_add`.
- **Background Playback:** Uses GNOME Background Portal (`XdpBackground` / `GtkApplication` hold) when the user closes the window while playing.
- **Trade-offs:** Slightly more explicit callback/future plumbing than `async/await`, but rock-solid across Python 3.15, native Fedora, and Flatpak runtimes, since both `ytmusicapi` and `yt-dlp` are synchronous libraries.

### Approach 2 (Rejected): Unified `asyncio` + GLib Event Loop (`gi.events`)
- **Design:** Bridge Python `asyncio` onto GLib's main loop so UI handlers use `async/await` directly.
- **Why Rejected:** `ytmusicapi` and `yt-dlp` are blocking synchronous libraries anyway (still requiring `asyncio.to_thread`), and `gi.events` / Python 3.15 event-loop policy bridging introduces cross-distro and Flatpak fragility for little benefit.

### Approach 3 (Rejected): Client–Daemon Split (`cadenced` + Thin GTK4 UI)
- **Design:** Headless background daemon exposing playback/API over D-Bus/Unix socket, with a thin GTK4 frontend.
- **Why Rejected:** High v1 complexity (IPC protocol, daemon lifecycle, Flatpak sandboxing hurdles) that isn't justified when GNOME's Background Portal already handles background playback cleanly in a single process.

**Selection Rationale:** User requested "whichever works fine for every user"—Approach 1 maximizes cross-system reliability, simplicity, and maintainability.

---

## 5. Detailed Design

### 5.1 Authentication & Credentials (`cadence/core/auth.py`)
- **Primary Flow (One-Click Browser Cookie Import):**
  - Targets the user's default signed-in Google account (`authuser=0`) in v1.
  - Detects installed Firefox and Chromium/Chrome profiles (respecting native vs. Flatpak paths when accessible) and extracts `music.youtube.com` / `.youtube.com` cookies (`SAPISID`, `__Secure-3PAPISID`, `SID`, etc.) using `yt-dlp`'s cookie extraction / SQLite copy-on-read (to avoid browser DB lock errors).
  - Builds both the `ytmusicapi` browser auth headers (`Authorization: SAPISIDHASH ...`, `Cookie`, `X-Goog-AuthUser`) and a Netscape-format cookie payload (passed in-memory or via ephemeral `0600` temp file in `$XDG_RUNTIME_DIR`) for `yt-dlp` so Premium 256kbps streams work seamlessly.
- **Fallback Flow (Manual Paste / File Import):**
  - User can paste raw request headers (copied from browser DevTools on `music.youtube.com`) or select an exported `cookies.txt` file via `Gtk.FileDialog`.
- **Secure Storage:**
  - Credentials (session cookies/headers and ListenBrainz token) are stored in **GNOME Keyring** via `libsecret` (`gi.repository.Secret`), with schema `io.github.cadence_music.Cadence`.
  - If GNOME Keyring is unavailable (e.g., minimal WM or headless test), fall back to an explicit warning + `0600` file in `$XDG_CONFIG_HOME/cadence/` *(agent call)*.
- **Session Expiry:** When `ytmusicapi` or `yt-dlp` returns an auth error (401/403), show an inline `AdwBanner` prompting one-click re-import without wiping local library cache or downloads.

### 5.2 Audio Engine & Playback (`cadence/audio/`)
- **GStreamer `playbin3` Engine (`player.py`):**
  - Uses `Gst.ElementFactory.make("playbin3")` with `audio-sink` defaulting to PipeWire/PulseAudio auto-sink (`autoaudiosink`).
  - **Stream Resolution:** Before playback, checks local SQLite cache/downloads first; if present on disk, plays `file://` URI instantaneously. Otherwise resolves the direct audio stream URL via `yt-dlp` (respecting user's quality preset: Low ~64kbps, Normal ~128kbps, High/Best Opus ~160kbps or Premium 256kbps AAC `m4a`).
  - **Gapless & Pre-fetching:** When a track starts playing (or reaches 50% / last 30s), pre-resolves the next track's stream URL in the background worker pool. Connects to `playbin3`'s `about-to-finish` signal to hand over the next URI seamlessly.
  - **Stream URL Expiry Handling:** YouTube stream URLs expire after ~6 hours; resolved URLs are cached in memory with a TTL (e.g., 2 hours) and automatically re-resolved on HTTP 403/playback error.
- **Queue, Autoplay & Session Persistence** *(agent call)*:
  - Playing a single track (e.g., from Search or Home) automatically fetches a YTM watch playlist (`get_watch_playlist`) to populate "Up Next" when Autoplay is enabled (default on, toggleable in the Queue pane). Playing an album or playlist queues that collection directly, with Autoplay extending the queue at the end if enabled.
  - Active queue, current track index, shuffle/repeat state, and playback position are persisted to SQLite (`playback_state` table) on track change and clean shutdown, restoring smoothly on next launch (re-resolving expired stream URLs on play).
- **YouTube Music History Sync:**
  - Enabled by default (with a Preferences toggle to disable). When a track starts/plays, Cadence reports playback back to YouTube Music via `ytmusicapi.get_song()` + `ytmusicapi.add_history_item()` on the background worker pool so YTM's History, Home recommendations, and Radio stay in sync.
  - The `History` sidebar view displays YouTube Music's server-side history when online.
- **MPRIS2 Service (`mpris.py`):**
  - Exposes `org.mpris.MediaPlayer2.cadence` on the session D-Bus (`org.mpris.MediaPlayer2` and `org.mpris.MediaPlayer2.Player`) via `Gio.DBusConnection`.
  - Supports Play, Pause, PlayPause, Next, Previous, Stop, Seek, SetPosition, LoopStatus, Shuffle, Volume, and full `Metadata` (title, artist, album, length, local `file://` artwork path).
- **Background Playback:**
  - When enabled in Preferences (default on), closing the main window hides it and holds the `AdwApplication` active while audio is playing, requesting background permission via `Xdp.Portal.request_background` (`libportal` / D-Bus `org.freedesktop.portal.Background`) so GNOME Shell shows Cadence in the Background Apps indicator.

### 5.3 Offline Downloads & Local Cache (`cadence/core/storage.py`)
- **Storage Locations (XDG compliant):**
  - SQLite database: `$XDG_DATA_HOME/cadence/cadence.db`
  - Downloaded & auto-cached audio files: `$XDG_DATA_HOME/cadence/downloads/<video_id>.<ext>`
  - Cached album artwork thumbnails: `$XDG_CACHE_HOME/cadence/artwork/<hash>.jpg`
- **SQLite Schema (Core Tables):**
  - `tracks(video_id PK, title, artists_json, album, album_id, duration_sec, thumbnail_url, local_path, file_size_bytes, codec, bitrate, is_explicit_download, last_played_at, downloaded_at)`
  - `playlists(playlist_id PK, title, description, thumbnail_url, is_downloaded, synced_at)`
  - `playlist_tracks(playlist_id, video_id, position)`
  - `playback_state(id PK, queue_json, current_index, position_sec, shuffle, repeat_mode, autoplay, updated_at)`
  - `pending_scrobbles(id PK, video_id, title, artist, album, listened_at, attempts)`
- **Offline Behavior & Playlist Sync:**
  - When offline, only the **Downloads** view is browsable and playable (online-only views show a clean `AdwStatusPage` offline notice with a one-click jump to Downloads).
  - For downloaded playlists (`playlists.is_downloaded = 1`), Cadence automatically reconciles and syncs added/removed remote tracks in the background when connectivity returns.
- **Eviction & Auto-Cache Policy:**
  - **Explicit downloads** (`is_explicit_download = 1`, from clicking Download on a track/album/playlist) are pinned and never auto-evicted.
  - **Auto-cache** (configurable toggle + size cap, default 1 GB *(agent call)*) saves streamed tracks locally in the background; when total auto-cache size exceeds the cap, evicts least-recently-played non-pinned tracks.
  - Users can clear auto-cache or manage downloads in Preferences.

### 5.4 Lyrics (`cadence/core/lyrics.py`)
- Two-tier lookup (cached in memory per session):
  1. **Synced Lyrics (LRCLIB):** Query `https://lrclib.net/api/get` with track title, artist, album, and duration. Parse LRC timestamps (`[mm:ss.xx]`).
  2. **Fallback Static Lyrics (YouTube Music):** Fetch browse lyrics via `ytmusicapi.get_lyrics()`.
- **UI Behavior:** Synced lyrics highlight the active line in real time based on GStreamer playback position, auto-scroll smoothly, and allow clicking any line to seek to that timestamp. Static lyrics render as clean scrollable text.

### 5.5 ListenBrainz Scrobbling (`cadence/core/scrobbler.py`)
- Opt-in via Preferences (user enters their ListenBrainz User Token, stored in GNOME Keyring).
- Sends `playing_now` when a track starts.
- Submits a `single` listen once the user has listened to at least 50% of the track or 4 minutes (whichever comes first), following ListenBrainz guidelines.
- If offline or API fails, queues the listen in SQLite `pending_scrobbles` and flushes automatically when connectivity returns.

### 5.6 UI Layout & Navigation (`cadence/ui/`)
```
+-------------------------------------------------------------------+
| [=]  Cadence             [Search...]              [Queue/Lyrics]  |
+------------------+--------------------------------+---------------+
|  Home            |                                |  Queue|Lyrics |
|  Search          |   Main Content View            |               |
|  Explore         |   (Home Shelves / Album /      |  Up Next:     |
|                  |    Playlist / Search Results)  |  1. Track A   |
|  LIBRARY         |                                |  2. Track B   |
|  Liked Songs     |   [Track list with like,       |  3. Track C   |
|  Playlists       |    download, queue actions]    |               |
|  Albums          |                                |  (or synced   |
|  Artists         |                                |   lyrics)     |
|  History         |                                |               |
|  Downloads       |                                |               |
+------------------+--------------------------------+---------------+
| [Art] Title - Artist   |<| [>] |>|  01:24 ====o------ 03:45  Vol  |
+-------------------------------------------------------------------+
```
- **Window:** `AdwApplicationWindow` wrapping an `AdwNavigationSplitView` (sidebar + content) and a collapsible right-side `AdwOverlaySplitView` (or side flap) for the Queue & Lyrics pane, docked above a persistent bottom Player Bar.
- **Adaptive Breakpoints:** On narrow widths (< 720px), the sidebar collapses into an overlay drawer and the Queue/Lyrics pane opens as an overlay sheet.
- **Visual Theme — BitChord-Inspired + Native GNOME (`cadence/ui/theme.py` & `style.css`):**
  - Built cleanly on top of **Libadwaita** so all widgets, spacing, dark/light system preference, and Wayland window chrome remain 100% native GNOME.
  - **Dynamic Artwork-Driven Accent:** Extracts a harmonious vibrant accent and subtle ambient tint from the active track's album cover (using lightweight `GdkPixbuf` / Pillow palette quantization on the worker thread) and updates GTK4 CSS variables (`--accent-bg-color`, `--accent-color`, ambient surface tints) with smooth contrast clamping for both light and dark modes.
  - **Theme Modes (in Preferences):** Follow System (GNOME Light/Dark), **OLED True Black** dark variant (`#000000` canvas with elevated `#0f0f12` cards), and toggleable **Dynamic Artwork Accent** vs. **Native GNOME System Accent**.
  - **Frosted/Translucent Surfaces:** Bottom player bar and floating header overlays use subtle translucent/frosted GTK4 CSS surfaces with crisp hairlines over scrollable content.
  - **Immersive Now Playing & Synced Lyrics:** Generous whitespace, bold typography, prominent rounded album art cards, optional blurred ambient album-art backdrop behind the Now Playing / Lyrics pane, and BitChord/Apple-Music-style synced lyrics (active line highlighted & scaled, surrounding lines gently dimmed, smooth auto-scroll, click any line to seek).
- **Preferences (`AdwPreferencesDialog`):** Account (status, re-import cookies, sign out), Appearance (theme mode including OLED Black, dynamic artwork accent toggle, blurred lyrics/Now Playing backdrop toggle), Playback (audio quality preset, gapless, YTM history sync toggle, background playback), Storage (auto-cache toggle, cache size limit, clear cache), Integrations (ListenBrainz enable + token).
- **Onboarding:** On first launch without stored credentials, present a clean `AdwStatusPage` welcoming the user with "Import from Browser" (auto-detected Firefox/Chrome buttons) and "Paste Cookies / Headers", plus an option to browse unauthenticated (search/public charts only) if desired *(agent call)*.

### 5.7 Packaging & Build System
- **Build System:** Meson (`meson.build`), GResources (`.gresource.xml`), GSettings schema (`io.github.cadence_music.Cadence.gschema.xml`), `.desktop` file, Metainfo XML (`.metainfo.xml`), and scalable SVG icon.
- **Local Fedora Dev Runner:** A helper script/venv setup (`--system-site-packages` to inherit system GTK4/Adwaita/GStreamer PyGObject bindings while installing `ytmusicapi`, `yt-dlp`, `requests` cleanly into `.venv/`) so the app can be launched directly with a single command during development.
- **Flatpak:** `build-aux/flatpak/io.github.cadence_music.Cadence.json` targeting `org.gnome.Platform` / `org.gnome.Sdk` with Python dependency modules, GStreamer audio codecs, and a bundled JS runtime (`quickjs` or `deno`) required by modern `yt-dlp` for YouTube player JS challenges. *(Agent call: treated as a Flathub-ready structural manifest in v1 while native Fedora dev is the primary locally verified target, since `flatpak-builder` is not installed on this machine.)*

---

## 6. Agent Calls (For User Confirmation)

The following defaults were chosen to keep the design cohesive—please flag any you want changed:
1. **License:** `GPL-3.0-or-later` (standard for GNOME/GTK4 apps).
2. **App ID:** `io.github.cadence_music.Cadence` (easy to change to your GitHub username later).
3. **Default Auto-Cache Cap:** 1 GB (configurable in Preferences).
4. **Keyring Fallback:** If GNOME Keyring is unavailable, fall back to a `0600` file in `$XDG_CONFIG_HOME/cadence/` with a warning.
5. **Unauthenticated Browse Mode:** Allow browsing/searching public YouTube Music content before signing in, while keeping Library/Liked Songs/Playlists gated behind login.
6. **Queue, Autoplay & Session Persistence:** Autoplay populates Up Next via `get_watch_playlist` when playing a single track (default on, toggleable); queue, current track, and playback position persist across restarts.
7. **v1 Catalog Scope:** Includes `Explore` (Charts, Moods & Genres, New Releases) and full standard Library mutations (like/unlike, playlist CRUD, save/remove albums & playlists, subscribe/unsubscribe artists); defers YouTube Music Uploaded Songs (`get_library_upload_*`) to v2.
8. **Flatpak Verification Scope:** Manifest includes a bundled JS runtime for `yt-dlp` and GStreamer codecs as a Flathub-ready structural manifest, with native Fedora dev as the primary verified target for v1.

---

## 7. Left to the Builder

- Exact GTK4 widget hierarchy details (e.g., `Gtk.ListView` vs. `Gtk.ListBox` with `Gio.ListStore` for large playlists, `Gtk.FlowBox` for album grids) and CSS polish.
- Exact thread-pool sizing, artwork disk-cache eviction threshold, and HTTP retry backoff timings.
- SQLite schema versioning/migration helper implementation.
- Blueprint (`.blp`) vs. standard GTK4 XML (`.ui`) template choice (prefer standard `.ui` XML or pure Python if `blueprint-compiler` is not installed locally).
- Unit test suite layout (`pytest`) for `cadence/core/`.
