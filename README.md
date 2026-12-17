<div align="center">

<img src="data/icons/hicolor/scalable/apps/io.github.cadence_music.Cadence.svg" alt="Cadence Icon" width="108" />

# Cadence

**A flagship, privacy-first native Linux desktop client for YouTube Music — built with GTK4, Libadwaita, and GStreamer.**

[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue.svg)](LICENSE)
[![GTK4 & Libadwaita](https://img.shields.io/badge/UI-GTK4%20%2B%20Libadwaita-4a86cf.svg)](https://gnome.pages.gnome.org/libadwaita/)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab.svg)](pyproject.toml)
[![GitHub Repo](https://img.shields.io/badge/GitHub-aayush010904%2Fcadence-181717.svg?logo=github)](https://github.com/aayush010904/cadence)

<br />

<img src="assets/preview-now-playing.png" alt="Cadence Now Playing with Seamless Synced Lyrics" width="880" />

</div>

---

## Screenshots

<table>
  <tr>
    <td width="50%" align="center">
      <img src="assets/preview-home.png" alt="Cadence Home View (Adwaita Dark)" />
      <br />
      <sub><b>Dark Mode</b> — Native Libadwaita sidebar, Back/Forward history, and persistent player bar</sub>
    </td>
    <td width="50%" align="center">
      <img src="assets/preview-light.png" alt="Cadence Home View (Adwaita Light)" />
      <br />
      <sub><b>Light Mode</b> — Adaptive Adwaita Light theme with dynamic artwork accent and Up Next queue</sub>
    </td>
  </tr>
</table>

---

## Features

- **Apple Music–Inspired Seamless Now Playing:**
  - Full-bleed blurred artwork backdrop with a Libadwaita-tinted ambient canvas and **zero boxy containers** behind Lyrics & Up Next.
  - **Progressive Blur & Focus:** Active synced lyric lines stay razor-sharp while surrounding lines and distant queue tracks soften gently — and sharpen instantly when you scroll or hover.
  - **Click-to-Seek Lyrics:** Click any timestamped lyric line to jump straight to that moment in the song (with automatic 5-second pause on manual scrolling so the UI never fights you).
  - **Fullscreen Mode (`F11`):** Dedicated fullscreen toggle in the Now Playing header bar for distraction-free listening.
- **Flagship GNOME / Libadwaita Experience:**
  - **Responsive `Adw.OverlaySplitView`:** Collapses smoothly into an overlay drawer on half-screen tiled windows, with linked **Back / Forward** navigation (`Alt+Left` / `Alt+Right`).
  - **Profile Hub:** Circular user avatar (or **Sign In** pill when signed out) with quick access to **Liked Songs**, **Playlists**, **Listening History**, **Preferences** (`Ctrl+,`), **Keyboard Shortcuts** (`Ctrl+?`), **About**, and **Sign Out** with confirmation.
  - **System Accent & Theme Modes:** Honors your GNOME System Accent Color out of the box, with optional **Dynamic Artwork Accent** (WCAG `>= 4.5:1` contrast clamping), **Follow System**, **Light**, **Dark**, and **OLED True Black** (`#000000`).
- **GStreamer `playbin3` Audio Engine:**
  - Quality presets (`low`, `normal`, `high`, `best` including Premium 256 kbps AAC / high-bitrate Opus) with direct progressive HTTPS seeking.
  - Next-track pre-fetching, gapless `about-to-finish` transitions, URL TTL caching, and automatic single-shot HTTP 403 refresh with position restore.
- **Offline Downloads & Auto-Cache:**
  - Explicit downloads for songs, albums, and playlists (pinned and never auto-evicted) plus configurable LRU auto-cache.
- **Desktop Integration:**
  - Full **MPRIS2** (`org.mpris.MediaPlayer2.cadence`) for media keys, GNOME Quick Settings, KDE Media Player, Waybar, and `playerctl`.
  - **Background Portal** (`Xdp.Portal.request_background`) to keep audio playing cleanly when the window is closed.
- **Zero-Telemetry Privacy:**
  - Opt-in **LRCLIB** synced lyrics and opt-in **ListenBrainz** scrobbling (both **OFF** by default).

---

## Keyboard Shortcuts

| Shortcut | Action |
|---|---|
| `Ctrl+K` / `Ctrl+F` | Search Music |
| `Alt+Left` / `Alt+Right` | Go Back / Go Forward |
| `F9` | Toggle Navigation Sidebar |
| `Ctrl+N` | Expand / Collapse Now Playing |
| `F11` | Toggle Fullscreen |
| `Escape` | Exit Fullscreen / Close Now Playing |
| `Space` | Play / Pause |
| `Ctrl+,` | Open Preferences |
| `Ctrl+?` | Keyboard Shortcuts |
| `Ctrl+Q` | Quit Cadence |

---

## Installation (GNOME & Non-GNOME Desktops)

Cadence runs natively on **GNOME**, **KDE Plasma**, **Hyprland**, **Sway**, **XFCE**, **Cinnamon**, and **COSMIC** on both Wayland and X11.

### 1. Install System Dependencies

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

### 2. Install to Your App Menu (Recommended, No Root Required)

```bash
git clone https://github.com/aayush010904/cadence.git
cd cadence
./scripts/install-user.sh
```

This creates `.venv`, compiles GResources and GSettings schemas, installs `~/.local/bin/cadence`, and registers the desktop entry and icon so Cadence appears in your App Launcher immediately.

To uninstall later (preserving your downloaded music):
```bash
./scripts/uninstall-user.sh
```

### 3. Run in Development Mode

```bash
./scripts/dev-run.sh
```

### 4. Flatpak Build

```bash
flatpak-builder --user --install --force-clean \
  build-flatpak build-aux/flatpak/io.github.cadence_music.Cadence.json
flatpak run io.github.cadence_music.Cadence
```

---

## Privacy & Security

- **Zero Telemetry:** No analytics, crash reporting, update pings, or background tracking.
- **Hardened XDG Permissions:** All Cadence directories (`$XDG_DATA_HOME/cadence`, `$XDG_CACHE_HOME/cadence`, `$XDG_CONFIG_HOME/cadence`) use mode `0700`; all data files, downloads, and ephemeral cookie files enforce mode `0600`.
- **Keyring Storage:** Credentials are stored in **GNOME Keyring** / **KWallet** (`libsecret`, schema `io.github.cadence_music.Cadence`), falling back to a `0600` local file only if no Secret Service daemon is available.
- **Log Secret Redaction:** Cookies, `Authorization`, `SAPISIDHASH`, and ListenBrainz tokens are automatically redacted from logs.

| Outbound Endpoint | Purpose | Default State |
|---|---|---|
| `music.youtube.com` | Catalog browsing, search, library, fallback lyrics, history sync | Active (`sync-ytm-history` toggleable in Preferences) |
| `*.googlevideo.com` / `youtube.com` | Audio stream resolution & offline downloads | Active during playback / downloads |
| `lh3.googleusercontent.com` / `i.ytimg.com` | Album, track, and avatar artwork | Active (cached locally) |
| `lrclib.net` | Time-synced LRC lyrics | **OFF by default** (opt-in) |
| `api.listenbrainz.org` | Listen scrobbling | **OFF by default** (opt-in) |

---

## Testing & Verification

```bash
# Headless unit & UI smoke tests
.venv/bin/pytest tests/ -v

# Meson build & desktop/metainfo validation
meson setup build --wipe && meson compile -C build
meson test -C build --verbose
```

---

## Author & License

Created by **Aayush Chauhan** — [github.com/aayush010904/cadence](https://github.com/aayush010904/cadence).

Contributions and bug reports are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.

Cadence is licensed under the **GNU General Public License v3.0 or later** (`GPL-3.0-or-later`). See [LICENSE](LICENSE).
