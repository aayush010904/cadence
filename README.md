# Cadence

A lightweight, native GNOME desktop client for YouTube Music built with **GTK4**, **Libadwaita**, and **GStreamer `playbin3`** — with zero Electron or WebKitGTK overhead.

## Features

- **Native GNOME Interface:** Pure Python + GTK4 + Libadwaita (`Adw.NavigationSplitView`, `Adw.OverlaySplitView`, adaptive narrow breakpoints, native Wayland support).
- **BitChord-Inspired Visual Polish:**
  - Dynamic artwork-driven accent color extraction with WCAG contrast clamping (`>= 4.5:1`).
  - Frosted/translucent player bar and floating overlays.
  - Theme modes: **Follow System**, **Light**, **Dark**, and **OLED True Black** (`#000000` canvas).
  - Optional blurred ambient album-art backdrop in the Now Playing / Lyrics pane.
- **GStreamer `playbin3` Audio Engine:**
  - Bitrate quality presets (`low`, `normal`, `high`, `best` including Premium 256 kbps AAC / high-bitrate Opus).
  - Next-track pre-fetching and seamless gapless `about-to-finish` handover.
  - Automatic stream URL TTL caching and single-shot HTTP 403 refresh with position restore.
  - Queue management, shuffle/repeat, YTM Watch Radio autoplay, and session state persistence across restarts.
- **Offline Downloads & LRU Auto-Cache:**
  - Explicit downloads for tracks, albums, and playlists (pinned and never auto-evicted) with background playlist reconciliation when online.
  - Configurable auto-cache (default 1024 MiB, 128–32768 MiB range) with LRU eviction that protects explicit downloads and the active track.
- **Desktop Integration:**
  - Full **MPRIS2** service (`org.mpris.MediaPlayer2.cadence`) for media keys, GNOME Shell panel, and lock screen controls.
  - **GNOME Background Portal** (`Xdp.Portal.request_background`) to keep audio playing cleanly when the window is closed.
- **Catalog, Library, Lyrics & Scrobbling:**
  - Browse **Home**, **Explore**, **Search**, **Liked Songs**, **Playlists** (create/edit/delete/reorder items), **Albums**, **Artists**, **History**, and **Downloads**.
  - Time-synced LRC lyrics (click any line to seek) via opt-in LRCLIB with YouTube Music static lyrics fallback.
  - Opt-in **ListenBrainz** `playing_now` and scrobbling (50% or 4 minutes threshold) with an offline SQLite retry queue.

## Architecture

Cadence uses a modular three-layer layout with all blocking network, `yt-dlp`, HTTP, and SQLite write I/O offloaded to a `WorkerPool` (`ThreadPoolExecutor`) and marshaled back to the GTK main loop via `GLib.idle_add`:

- `cadence/core/` — Pure Python business logic with **zero `Gtk`/`Adw`/`Gdk`/`Gsk` imports** (headlessly unit-tested): models, logging redaction, worker pool, SQLite storage, authentication, `ytmusicapi` adapter, `yt-dlp` stream resolver, queue, lyrics, and scrobbler.
- `cadence/audio/` — GStreamer `playbin3` playback engine (`player.py`) and MPRIS2 D-Bus service (`mpris.py`).
- `cadence/ui/` — GTK4 / Libadwaita views, dialogs, dynamic artwork theme manager, and disk artwork cache.

## Privacy & Security Guarantees

- **Zero Telemetry:** No analytics, no crash reporting, no update checks, and no unsolicited background pings.
- **Hardened XDG Permissions:**
  - All Cadence XDG directories (`$XDG_DATA_HOME/cadence`, `$XDG_DATA_HOME/cadence/downloads`, `$XDG_CACHE_HOME/cadence`, `$XDG_CACHE_HOME/cadence/artwork`, `$XDG_CONFIG_HOME/cadence`) are created with mode `0700`.
  - All sensitive/local files (`cadence.db`, `cadence.db-wal`, `cadence.db-shm`, fallback `credentials.json`, downloaded audio, cached artwork, ephemeral cookie files) enforce mode `0600`.
- **Keyring Credential Storage:**
  - YouTube Music session cookies/headers (`ytm_auth`) and ListenBrainz tokens (`listenbrainz_token`) are stored in **GNOME Keyring** (`libsecret` / `Secret-1`, schema `io.github.cadence_music.Cadence`).
  - Falls back to `$XDG_CONFIG_HOME/cadence/credentials.json` (`0600` file inside a `0700` directory) **only** when GNOME Keyring is unavailable, logging a non-secret warning.
- **Ephemeral `yt-dlp` Cookie Files:**
  - Created only for the duration of a `yt-dlp` stream resolution or download inside `$XDG_RUNTIME_DIR/cadence` (`0700`, or a `0700` per-UID temp dir if `$XDG_RUNTIME_DIR` is unavailable).
  - Each call writes a unique randomized `0600` file, unlinks it immediately in `finally:`, and cleans up any leftovers on process exit.
- **Secret Redaction in Logs:**
  - `SecretRedactingFilter` on the `"cadence"` logger and a silent `yt-dlp` logger ensure `Cookie`, `Authorization`, `SAPISID`, `__Secure-3PAPISID`, `SID`, `SAPISIDHASH`, Netscape cookie payloads, and ListenBrainz tokens are never written to logs.

## Outbound Network Endpoints & Privacy Defaults

| Endpoint | Purpose | Default State | What Leaves Your Machine |
|---|---|---|---|
| `music.youtube.com` / `youtubei.googleapis.com` | Catalog browsing, search, library management, fallback lyrics, and playback history sync | Catalog active when browsing; `sync-ytm-history` is **ON** by default (toggleable in Preferences) | Search queries, browse/mutation requests, session cookies (`SAPISIDHASH`) when signed in, and played video IDs when `sync-ytm-history` is enabled |
| `*.googlevideo.com` / `youtube.com` | Audio stream resolution & offline downloads (`yt-dlp` / GStreamer) | Active when playing or downloading non-cached tracks | Video ID stream requests and ephemeral session cookies (when signed in) |
| `lh3.googleusercontent.com` / `i.ytimg.com` | Album, track, playlist, and artist artwork thumbnails | Active when displaying uncached artwork | Thumbnail image URL requests (cached locally in `$XDG_CACHE_HOME/cadence/artwork`) |
| `lrclib.net` | Time-synced LRC lyrics (`GET /api/get`) | **OFF by default** (opt-in via `lrclib-enabled`) | Track title, artist, album, and duration — **zero** HTTP requests made when disabled |
| `api.listenbrainz.org` | Playing-now & listen scrobbling (`POST /1/submit-listens`) | **OFF by default** (opt-in via `listenbrainz-enabled`) | Track metadata, timestamps, and your ListenBrainz token — **zero** HTTP requests or local pending scrobbles created when disabled |

## Local Fedora Setup & Running

### Prerequisites (Fedora Linux)

Ensure system GTK4, Libadwaita, GStreamer, libsecret, libportal, Meson, and PyGObject bindings are installed:

```bash
sudo dnf install \
  python3 python3-gobject gtk4 libadwaita gstreamer1 gstreamer1-plugins-base \
  gstreamer1-plugins-good gstreamer1-plugins-bad-free libsecret libportal \
  meson ninja-build desktop-file-utils appstream
```

### Run Locally

Use the development runner script, which creates `.venv` (`--system-site-packages` so it inherits Fedora's PyGObject typelibs while installing `ytmusicapi`, `yt-dlp`, `requests`, and `pytest`), compiles Meson schemas/resources, and launches Cadence:

```bash
./scripts/dev-run.sh
```

## Authentication Guide

1. **One-Click Browser Import (Recommended):**
   - Sign in to [`music.youtube.com`](https://music.youtube.com) in Firefox or a Chromium-based browser (Chrome, Chromium, Brave, Vivaldi, Edge — native or Flatpak installs).
   - Open Cadence's onboarding dialog (or **Preferences → Account → Import Cookies…**) and click **Import** on a detected profile.
   - Firefox cookies are read via a `0700` copy-on-read snapshot so the running browser's SQLite lock does not block import.
2. **Manual Paste / File Import (Useful inside Sandboxes or Locked Keyrings):**
   - **Paste Request Headers / Cookie Header:** Copy the `Cookie` header (or raw request headers) from browser DevTools on `music.youtube.com` (must include `SAPISID`, `__Secure-3PAPISID`, or `__Secure-1PAPISID`) and paste it into the **Manual Import** expander.
   - **Import `cookies.txt`:** Select an exported Netscape `cookies.txt` file via the file picker.
3. **Guest Mode:**
   - Choose **Browse Without Signing In** to explore public Home shelves, Explore charts, and Search without credentials.
4. **Single Account Scope (`authuser=0`):**
   - Cadence v1 targets your primary/default signed-in Google account (`X-Goog-AuthUser: 0`). Multi-account / Brand Account switching is not included in v1.

## Development & Verification

### Run Automated Tests (Headless)

```bash
.venv/bin/pytest tests/ -v
```

### Meson Build & Metadata Validation

```bash
meson setup build --wipe && meson compile -C build
desktop-file-validate build/data/io.github.cadence_music.Cadence.desktop
appstreamcli validate --no-net build/data/io.github.cadence_music.Cadence.metainfo.xml
```

## Flatpak Build

A Flathub-ready manifest is provided at `build-aux/flatpak/io.github.cadence_music.Cadence.json` targeting `org.gnome.Platform` / `org.gnome.Sdk` `48`, bundling `quickjs` (for `yt-dlp` YouTube player JS challenges) and the Python runtime dependencies alongside Cadence's Meson build:

```bash
flatpak-builder --user --install --force-clean \
  build-flatpak build-aux/flatpak/io.github.cadence_music.Cadence.json
flatpak run io.github.cadence_music.Cadence
```

> **Note for Flatpak users:** Inside the strict Flatpak sandbox, automatic browser profile detection cannot read host browser directories unless filesystem access is granted; use **Manual Import** (paste `Cookie`/request headers or select a `cookies.txt` file through the XDG FileChooser portal) for sandbox-clean sign-in.

## License

Cadence is licensed under the **GNU General Public License v3.0 or later** (`GPL-3.0-or-later`). See [LICENSE](LICENSE).
