# Cadence

A lightweight, privacy-focused native Linux desktop client for YouTube Music built with **GTK4**, **Libadwaita**, and **GStreamer `playbin3`** — with zero Electron or WebKitGTK overhead.

Works natively on **GNOME** as well as **KDE Plasma, Hyprland, Sway, XFCE, Cinnamon, and other Linux desktops**.

## Features

- **Native GTK4 + Libadwaita Interface:**
  - Unified header bar with **Minimize / Maximize / Close** window controls, **Back navigation history** (`Alt+Left`), and sidebar toggles.
  - **Resizable side panels** (`Gtk.Paned`) for both the left navigation sidebar and right Queue & Lyrics pane.
  - **Compact frosted bottom player bar** with strictly bounded `44×44` cover art.
  - **Expandable Metrolist-inspired Now Playing view:** Click the bottom player bar (or expand chevron) to slide up into an immersive full-window player with blurred ambient artwork backdrop, `320×320` rounded cover art, quick Like & Download actions, slim-cut seek bar, Material 3 Expressive transport controls, and side-by-side Synced Lyrics / Up Next queue (`Esc` or collapse chevron returns to the mini player).
- **BitChord-Inspired Dynamic Theming:**
  - Dynamic artwork-driven accent color extraction with WCAG contrast clamping (`>= 4.5:1`).
  - Theme modes: **Follow System**, **Light**, **Dark**, and **OLED True Black** (`#000000` canvas).
- **Frictionless Default-Browser Sign-In:**
  - Click **Sign in with YouTube Music** to open `music.youtube.com` in your **default browser** (Firefox, Zen, LibreWolf, Floorp, Chrome, Brave, Chromium, Vivaldi, Edge), then click **Connect Account** — no Chrome dependency and no DevTools copy-paste required.
- **GStreamer `playbin3` Audio Engine:**
  - Bitrate quality presets (`low`, `normal`, `high`, `best` including Premium 256 kbps AAC / high-bitrate Opus).
  - Next-track pre-fetching and seamless gapless `about-to-finish` handover.
  - Automatic stream URL TTL caching and single-shot HTTP 403 refresh with position restore.
  - Queue management, shuffle/repeat, YTM Watch Radio autoplay, and session state persistence across restarts.
- **Offline Downloads & LRU Auto-Cache:**
  - Explicit downloads for tracks, albums, and playlists (pinned and never auto-evicted) with background playlist reconciliation when online.
  - Configurable auto-cache (default 1024 MiB) with LRU eviction that protects explicit downloads and the active track.
- **Desktop Integration:**
  - Full **MPRIS2** service (`org.mpris.MediaPlayer2.cadence`) for media keys, panel widgets, and lock-screen controls on GNOME, KDE, Hyprland/playerctl, and XFCE.
  - **Background Portal** (`Xdp.Portal.request_background`) to keep audio playing cleanly when the window is closed.
- **Catalog, Library, Lyrics & Scrobbling:**
  - Browse **Home**, **Explore**, **Search**, **Liked Songs**, **Playlists** (create/edit/delete/reorder items), **Albums**, **Artists**, **History**, and **Downloads**.
  - Time-synced LRC lyrics (click any line to seek) via opt-in LRCLIB with YouTube Music static lyrics fallback.
  - Opt-in **ListenBrainz** `playing_now` and scrobbling (50% or 4 minutes threshold) with an offline SQLite retry queue.

## Privacy & Security Guarantees

- **Zero Telemetry:** No analytics, no crash reporting, no update checks, and no unsolicited background pings.
- **Hardened XDG Permissions:**
  - All Cadence XDG directories (`$XDG_DATA_HOME/cadence`, `$XDG_CACHE_HOME/cadence`, `$XDG_CONFIG_HOME/cadence`) are created with mode `0700`.
  - All local data files (`cadence.db`, fallback `credentials.json`, downloaded audio, cached artwork, ephemeral cookie files) enforce mode `0600`.
- **Keyring Credential Storage:**
  - YouTube Music session cookies/headers (`ytm_auth`) and ListenBrainz tokens (`listenbrainz_token`) are stored in your desktop Secret Service keyring (**GNOME Keyring** or **KWallet** via `libsecret` / `Secret-1`, schema `io.github.cadence_music.Cadence`).
  - Falls back to `$XDG_CONFIG_HOME/cadence/credentials.json` (`0600` file inside a `0700` directory) **only** when no Secret Service daemon is running.
- **Ephemeral `yt-dlp` Cookie Files:**
  - Created only for the duration of a `yt-dlp` stream resolution or download inside `$XDG_RUNTIME_DIR/cadence` (`0700`), written as randomized `0600` files, unlinked immediately in `finally:`, and cleaned up on process exit.
- **Secret Redaction in Logs:**
  - `SecretRedactingFilter` on the `"cadence"` logger (including exception tracebacks) and a silent `yt-dlp` logger ensure cookies, `Authorization`, `SAPISIDHASH`, and ListenBrainz tokens are never written to logs.

## Outbound Network Endpoints & Privacy Defaults

| Endpoint | Purpose | Default State | What Leaves Your Machine |
|---|---|---|---|
| `music.youtube.com` / `youtubei.googleapis.com` | Catalog browsing, search, library management, fallback lyrics, and playback history sync | Catalog active when browsing; `sync-ytm-history` is **ON** by default (toggleable in Preferences) | Search queries, browse/mutation requests, session cookies (`SAPISIDHASH`) when signed in, and played video IDs when `sync-ytm-history` is enabled |
| `*.googlevideo.com` / `youtube.com` | Audio stream resolution & offline downloads (`yt-dlp` / GStreamer) | Active when playing or downloading non-cached tracks | Video ID stream requests and ephemeral session cookies (when signed in) |
| `lh3.googleusercontent.com` / `i.ytimg.com` | Album, track, playlist, and artist artwork thumbnails | Active when displaying uncached artwork | Thumbnail image URL requests (cached locally in `$XDG_CACHE_HOME/cadence/artwork`) |
| `lrclib.net` | Time-synced LRC lyrics (`GET /api/get`) | **OFF by default** (opt-in via `lrclib-enabled`) | Track title, artist, album, and duration — **zero** HTTP requests made when disabled |
| `api.listenbrainz.org` | Playing-now & listen scrobbling (`POST /1/submit-listens`) | **OFF by default** (opt-in via `listenbrainz-enabled`) | Track metadata, timestamps, and your ListenBrainz token — **zero** HTTP requests or local pending scrobbles created when disabled |

## Installation (GNOME & Non-GNOME Desktops)

### 1. Install System Dependencies

Cadence runs on **any Linux desktop environment** (GNOME, KDE Plasma, Hyprland, Sway, XFCE, Cinnamon, COSMIC) as long as GTK4, Libadwaita, GStreamer, and PyGObject are installed:

**Fedora:**
```bash
sudo dnf install \
  python3 python3-gobject gtk4 libadwaita gstreamer1 gstreamer1-plugins-base \
  gstreamer1-plugins-good gstreamer1-plugins-bad-free libsecret libportal \
  nodejs desktop-file-utils
```

**Ubuntu / Debian (24.04+):**
```bash
sudo apt install \
  python3 python3-venv python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 \
  gir1.2-gstreamer-1.0 gir1.2-secret-1 gir1.2-xdp-1.0 \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
  libglib2.0-bin nodejs desktop-file-utils
```

**Arch Linux / EndeavourOS / Manjaro:**
```bash
sudo pacman -S \
  python python-gobject gtk4 libadwaita gstreamer gst-plugins-base \
  gst-plugins-good gst-plugins-bad libsecret libportal nodejs desktop-file-utils
```

**openSUSE Tumbleweed:**
```bash
sudo zypper install \
  python3 python3-gobject gtk4 libadwaita gstreamer gstreamer-plugins-base \
  gstreamer-plugins-good gstreamer-plugins-bad libsecret-1-0 libportal1 \
  nodejs desktop-file-utils
```

> **Non-GNOME Desktop Notes (KDE Plasma, Hyprland, Sway, XFCE):**
> - **Keyring:** KDE Plasma's KWallet (with Secret Service API enabled) and `gnome-keyring-daemon` work out of the box. On minimal window managers (Hyprland/Sway) without a Secret Service daemon, Cadence automatically falls back to a `0600` local file in `~/.config/cadence/credentials.json`.
> - **Media Controls:** MPRIS2 works seamlessly with KDE's Media Player widget, Waybar/Polybar, and `playerctl`.
> - **Wayland / X11:** Both Wayland and X11 are supported natively by GTK4.

### 2. Install to Your App Menu (Recommended, No Root Required)

```bash
git clone https://github.com/<your-username>/cadence.git
cd cadence
./scripts/install-user.sh
```

This sets up `.venv`, compiles GResources and GSettings schemas, installs `~/.local/bin/cadence`, and registers the **Cadence icon and desktop entry** in `~/.local/share/applications` so Cadence appears in your App Menu / Launcher immediately.

To uninstall from your user menu later (preserving your downloaded music):
```bash
./scripts/uninstall-user.sh
```

### 3. Run Without Installing (Development Mode)

```bash
./scripts/dev-run.sh
```

## Authentication Guide

1. **Default Browser Sign-In (Recommended):**
   - Click **Sign in with YouTube Music** in Cadence to open `music.youtube.com` in your default browser (Firefox, Zen, LibreWolf, Chrome, Brave, etc.).
   - Sign in with your Google account, then return to Cadence and click **I'm Signed In — Connect Account**.
   - Firefox-based browsers are read via a `0700` copy-on-read snapshot so open browser SQLite locks never block import.
2. **Specific Browser / Manual Import:**
   - Expand **Other Sign-In Options** to pick a specific browser profile, paste request/Cookie headers, or import a Netscape `cookies.txt` file.
3. **Guest Mode:**
   - Choose **Browse Without Signing In** to explore public Home shelves, Explore charts, and Search without credentials.

## Testing & Verification

### Automated Test Suite (Headless)

```bash
.venv/bin/pytest tests/ -v
```

### Meson Build & Metadata Validation

```bash
meson setup build --wipe && meson compile -C build
meson test -C build --verbose
```

### Flatpak Build

A Flathub-ready manifest is provided at `build-aux/flatpak/io.github.cadence_music.Cadence.json` targeting `org.gnome.Platform` / `org.gnome.Sdk` `48` with bundled `quickjs`:

```bash
flatpak-builder --user --install --force-clean \
  build-flatpak build-aux/flatpak/io.github.cadence_music.Cadence.json
flatpak run io.github.cadence_music.Cadence
```

## Contributing

Contributions, bug reports, and testing on non-GNOME desktops are very welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, architecture rules, privacy invariants, and pull request guidelines.

## License

Cadence is licensed under the **GNU General Public License v3.0 or later** (`GPL-3.0-or-later`). See [LICENSE](LICENSE).
