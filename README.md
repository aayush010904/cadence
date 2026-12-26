<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg" />
  <img src="docs/assets/banner-light.svg" alt="Cadence — Native YouTube Music for Linux" width="840" />
</picture>

<p><strong>A native, privacy-first Linux desktop client for YouTube Music built with GTK4, Libadwaita, and GStreamer.</strong></p>

<p>
  <a href="#showcase">Showcase</a> &middot;
  <a href="#what-it-does">Features</a> &middot;
  <a href="#quick-start">Quick Start</a> &middot;
  <a href="#architecture">Architecture</a> &middot;
  <a href="#privacy-and-network">Privacy</a> &middot;
  <a href="#development">Development</a>
</p>

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-E11D48?style=flat-square&labelColor=1B1B1F" alt="License: GPL-3.0" /></a>
  <a href="https://gnome.pages.gnome.org/libadwaita/"><img src="https://img.shields.io/badge/UI-GTK4%20%2B%20Libadwaita-2A2A2E?style=flat-square&labelColor=1B1B1F" alt="GTK4 and Libadwaita" /></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.11%2B-2A2A2E?style=flat-square&labelColor=1B1B1F" alt="Python 3.11+" /></a>
  <a href="https://gstreamer.freedesktop.org/"><img src="https://img.shields.io/badge/Audio-GStreamer%20playbin3-2A2A2E?style=flat-square&labelColor=1B1B1F" alt="GStreamer playbin3" /></a>
  <a href="https://github.com/aayush010904/cadence"><img src="https://img.shields.io/badge/GitHub-aayush010904%2Fcadence-1B1B1F?style=flat-square&logo=github&logoColor=E4E1E7" alt="GitHub Repository" /></a>
</p>

<br />

<img src="assets/preview-now-playing.png" alt="Cadence Now Playing view with ambient artwork backdrop and synced lyrics" width="900" />
<br />
<sub><strong>Now Playing</strong> — Full-bleed blurred artwork backdrop, uncropped aspect-preserving cover art, clickable Artist and Album metadata, and progressive-focus synced lyrics.</sub>

</div>

---

## Showcase

<table>
  <tr>
    <td width="50%" align="center">
      <img src="assets/preview-home.png" alt="Cadence Home feed in dark mode" />
      <br />
      <sub><strong>Home Feed (Dark Mode)</strong> — In-place mood filter pills, Quick Picks grid, and horizontal carousels</sub>
    </td>
    <td width="50%" align="center">
      <img src="assets/preview-light.png" alt="Cadence Home feed in Adwaita Light mode" />
      <br />
      <sub><strong>Adwaita Light Mode</strong> — Adaptive light surfaces with dynamic artwork accent extraction</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="assets/preview-artist.png" alt="Cadence Artist view with portrait and discography" />
      <br />
      <sub><strong>Artist View</strong> — Left-aligned portrait, monthly audience metadata, Shuffle/Radio/Subscribe actions, and discography</sub>
    </td>
    <td width="50%" align="center">
      <img src="assets/preview-album.png" alt="Cadence Album view with centered ambient hero and tracklist" />
      <br />
      <sub><strong>Album View</strong> — Centered ambient hero, circular action controls, and numbered tracklist</sub>
    </td>
  </tr>
</table>

---

## What It Does

Cadence replaces heavy Electron wrappers with a native GTK4 desktop app that integrates directly with GNOME, KDE Plasma, Hyprland, Sway, XFCE, Cinnamon, and COSMIC on Wayland and X11.

| Area | Capabilities |
|---|---|
| **Fast Playback Engine** | GStreamer `playbin3` pipeline with quality presets (`low`, `normal`, `high`, `best`), sub-millisecond cached stream lookup, in-flight request deduplication, 2-track lookahead prefetching, gapless `about-to-finish` transitions, and automatic HTTP 403 stream refresh with position restore. |
| **Now Playing & Lyrics** | Uncropped aspect-preserving cover art that scales cleanly on window resize, plain clickable Artist and Album links, full-bleed ambient artwork backdrop, opt-in LRCLIB time-synced lyrics with click-to-seek and auto-pause on manual scroll, and dedicated `F11` fullscreen mode. |
| **Home, Moods & Discovery** | In-place mood filter pills (`All`, `Energize`, `Focus`, `Relax`, `Workout`, `Commute`) that load curated mood playlists and mixes right on Home, Quick Picks grid, horizontal shelves with crisp HiDPI (`2x`) artwork, and instant Artist and Album navigation from any title. |
| **Adaptive Desktop UI** | Dual `Adw.OverlaySplitView` drawers with multi-tier window breakpoints, Back/Forward navigation history (`Alt+Left` / `Alt+Right`), configurable interface scaling (`85%`–`140%`) and density (`Compact` / `Default`) inside Preferences, plus Follow System, Light, Dark, and OLED True Black (`#000000`) themes. |
| **Offline & System Integration** | Explicit downloads for tracks, albums, and playlists (pinned against eviction), configurable LRU auto-cache, full MPRIS2 (`org.mpris.MediaPlayer2.io.github.aayush010904.Cadence`) media keys and desktop widget support, and XDG Background Portal playback when the window closes. |
| **Privacy by Default** | Zero telemetry or analytics, opt-in LRCLIB lyrics and ListenBrainz scrobbling (both off by default), `0700`/`0600` XDG storage permissions, GNOME Keyring / KWallet (`libsecret`) credential storage, and automatic secret redaction in logs. |

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'primaryColor': '#1B1B1F', 'primaryTextColor': '#E4E1E7', 'primaryBorderColor': '#353438', 'lineColor': '#E11D48', 'secondaryColor': '#2A2A2E', 'tertiaryColor': '#131317'}}}%%
flowchart LR
    U["You (GTK4 / Libadwaita UI)"] --> H["Home, Moods, Search, Library"]
    H --> C["YouTube Music Catalog"]
    U --> P["AudioPlayer (GStreamer playbin3)"]
    P --> R["Stream Resolver + 2-Track Prefetch"]
    R --> O["Offline Cache & Downloads (SQLite)"]
    P --> M["MPRIS2 + Background Portal"]
    U --> L["Opt-in LRCLIB Synced Lyrics"]
```

---

## Quick Start

### Prebuilt Packages (x86_64 and aarch64)

Releases published with prebuilt packages carry a Flatpak bundle and an AppImage on the [Releases page](https://github.com/aayush010904/cadence/releases). On 64-bit ARM, replace `x86_64` with `aarch64`:

```bash
# Flatpak (needs the Flathub remote for the GNOME runtime)
flatpak install --user ./Cadence-x86_64.flatpak

# AppImage
chmod +x Cadence-x86_64.AppImage && ./Cadence-x86_64.AppImage
```

### 1. Install System Dependencies

<details open>
<summary><strong>Fedora</strong></summary>

```bash
sudo dnf install \
  python3 python3-gobject gtk4 libadwaita gstreamer1 gstreamer1-plugins-base \
  gstreamer1-plugins-good gstreamer1-plugins-bad-free libsecret libportal \
  nodejs desktop-file-utils
```

</details>

<details>
<summary><strong>Ubuntu / Debian (24.04+)</strong></summary>

```bash
sudo apt install \
  python3 python3-venv python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 \
  gir1.2-gstreamer-1.0 gir1.2-secret-1 gir1.2-xdp-1.0 \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
  libglib2.0-bin nodejs desktop-file-utils
```

</details>

<details>
<summary><strong>Arch Linux / EndeavourOS / Manjaro</strong></summary>

```bash
sudo pacman -S \
  python python-gobject gtk4 libadwaita gstreamer gst-plugins-base \
  gst-plugins-good gst-plugins-bad libsecret libportal nodejs desktop-file-utils
```

</details>

<details>
<summary><strong>openSUSE Tumbleweed</strong></summary>

```bash
sudo zypper install \
  python3 python3-gobject gtk4 libadwaita gstreamer gstreamer-plugins-base \
  gstreamer-plugins-good gstreamer-plugins-bad libsecret-1-0 libportal1 \
  nodejs desktop-file-utils
```

</details>

### 2. Install to Your App Menu (No Root Required)

```bash
git clone https://github.com/aayush010904/cadence.git
cd cadence
./scripts/install-user.sh
```

`install-user.sh` creates `.venv`, compiles GResources and GSettings schemas, installs `~/.local/bin/cadence`, and registers the `.desktop` entry and application icon so Cadence launches directly from your desktop app menu.

To uninstall while keeping your downloaded music:

```bash
./scripts/uninstall-user.sh
```

### 3. Run Directly from Source or Build a Flatpak

```bash
# Run in development mode without installing
./scripts/dev-run.sh
```

```bash
# Build and install user Flatpak
flatpak-builder --user --install --force-clean \
  build-flatpak build-aux/flatpak/io.github.aayush010904.Cadence.json
flatpak run io.github.aayush010904.Cadence
```

---

## Architecture

Cadence separates its pure-Python core (`cadence/core`) from GTK4/Libadwaita views (`cadence/ui`) and GStreamer/D-Bus integration (`cadence/audio`), enforced by automated import-isolation tests.

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'primaryColor': '#1B1B1F', 'primaryTextColor': '#E4E1E7', 'primaryBorderColor': '#353438', 'lineColor': '#E11D48', 'secondaryColor': '#2A2A2E', 'tertiaryColor': '#131317'}}}%%
flowchart TD
    subgraph UI["cadence/ui (GTK4 + Libadwaita)"]
        W["CadenceWindow & Adaptive Breakpoints"]
        V["Home, Search, Library, Artist & Album Views"]
        NP["NowPlayingView & PlayerBar"]
        TH["ThemeManager (Scale, Density, Dynamic Accent)"]
    end

    subgraph AUDIO["cadence/audio (GStreamer + D-Bus)"]
        AP["AudioPlayer (playbin3, Prefetch, Gapless)"]
        MP["MprisService (org.mpris.MediaPlayer2.io.github.aayush010904.Cadence)"]
    end

    subgraph CORE["cadence/core (Pure Python — Zero GTK Imports)"]
        YTM["YTMClient (ytmusicapi + Mood Feeds)"]
        SR["StreamResolver (yt-dlp + TTL Cache + Coalescing)"]
        ST["Storage (SQLite + 0600/0700 XDG Cache)"]
        AU["AuthManager (libsecret Keyring)"]
        LY["LyricsService & ListenBrainz Scrobbler"]
    end

    W --> V
    W --> NP
    W --> TH
    V --> YTM
    V --> AP
    NP --> AP
    NP --> LY
    AP --> SR
    AP --> ST
    AP --> MP
    YTM --> AU
```

```text
cadence/
├── audio/
│   ├── player.py            # GStreamer playbin3 engine, lookahead prefetch, gapless playback
│   └── mpris.py             # MPRIS2 D-Bus service
├── core/
│   ├── auth.py              # Keyring (libsecret) + hardened local credential storage
│   ├── lyrics.py            # Opt-in LRCLIB synced lyrics + YTM fallback
│   ├── models.py            # Track, Album, Artist, Playlist, Shelf, Lyrics dataclasses
│   ├── queue.py             # Queue, shuffle, and repeat state
│   ├── scrobbler.py         # Opt-in ListenBrainz scrobbling
│   ├── storage.py           # SQLite metadata, pinned downloads, LRU auto-cache
│   ├── stream_resolver.py   # Fast yt-dlp audio resolution, TTL cache, request coalescing
│   ├── workers.py           # Background thread pool with GLib main-loop dispatch
│   └── ytm_client.py        # ytmusicapi wrapper, high-res thumbnails, mood feeds
└── ui/
    ├── artwork.py           # HiDPI CrispArtPaintable & uncropped aspect-preserving loader
    ├── now_playing.py       # Full-bleed Now Playing view & synced lyrics pane
    ├── player_bar.py        # Persistent bottom player controls & clickable metadata
    ├── queue_lyrics_pane.py # Collapsible right-hand Queue & Lyrics drawer
    ├── theme.py             # Theme modes, dynamic WCAG-clamped accent, UI scale & density
    ├── window.py            # Dual Adw.OverlaySplitView shell & adaptive breakpoints
    ├── dialogs/             # Preferences (Appearance, Playback, Privacy), Onboarding, Playlists
    └── views/               # Home, Explore, Search, Library, Artist & Album detail views
data/
├── style.css                # Libadwaita dark/light/OLED stylesheet
├── io.github.aayush010904.Cadence.gschema.xml
└── icons/hicolor/scalable/apps/io.github.aayush010904.Cadence.svg
```

---

## Reference & Deep Dives

<details>
<summary><strong>Keyboard Shortcuts</strong></summary>

| Shortcut | Action |
|---|---|
| `Space` | Play / Pause |
| `Ctrl+K` / `Ctrl+F` | Focus Search |
| `Alt+Left` / `Alt+Right` | Navigate Back / Forward |
| `F9` | Toggle Left Navigation Sidebar |
| `Ctrl+N` | Expand / Collapse Now Playing |
| `F11` | Toggle Fullscreen |
| `Escape` | Exit Fullscreen or Close Now Playing |
| `Ctrl++` / `Ctrl+-` / `Ctrl+0` | Increase / Decrease / Reset Interface Scale (`85%`–`140%`) |
| `Ctrl+,` | Open Preferences |
| `Ctrl+?` | Show Keyboard Shortcuts |
| `Ctrl+Q` | Quit Cadence |

</details>

<details>
<summary><strong>Preferences, Display Scaling & Theme Modes</strong></summary>

Open **Preferences** (`Ctrl+,` or via the top-right profile menu) to configure:

- **Appearance:** Follow System, Light, Dark, or **OLED True Black** (`#000000`), optional **Dynamic Artwork Accent** (WCAG `>= 4.5:1` contrast clamped), **Interface Scale** (`85%` to `140%` in `5%` steps), and **Layout Density** (`Default` or `Compact`).
- **Audio & Cache:** Stream quality preset (`low`, `normal`, `high`, `best`), auto-cache size limit, and offline download management.
- **Privacy & Integrations:** Toggle YouTube Music playback history sync (`sync-ytm-history`), opt-in LRCLIB synced lyrics, and opt-in ListenBrainz scrobbling.

</details>

<details id="privacy-and-network">
<summary><strong>Privacy, Storage Permissions & Outbound Network Endpoints</strong></summary>

- **Zero Telemetry:** No analytics, crash reporting, update checks, or background tracking.
- **Hardened XDG Permissions:** `$XDG_DATA_HOME/cadence`, `$XDG_CACHE_HOME/cadence`, and `$XDG_CONFIG_HOME/cadence` are created with mode `0700`; database files, downloads, and ephemeral cookies enforce mode `0600`.
- **Credential Storage:** Auth cookies and tokens are stored in **GNOME Keyring** or **KWallet** (`libsecret`, schema `io.github.aayush010904.Cadence`), falling back to a `0600` local file only when no Secret Service daemon is running.
- **Log Redaction:** Cookies, `Authorization`, `SAPISIDHASH`, and ListenBrainz tokens are stripped automatically from logs.

| Outbound Endpoint | Purpose | Default State |
|---|---|---|
| `music.youtube.com` | Catalog browsing, mood feeds, search, library, fallback lyrics, history sync | Active (`sync-ytm-history` toggleable) |
| `*.googlevideo.com` / `youtube.com` | Audio stream resolution and offline downloads | Active during playback / downloads |
| `lh3.googleusercontent.com` / `i.ytimg.com` | High-resolution album, track, artist, and avatar artwork | Active (cached locally) |
| `lrclib.net` | Time-synced LRC lyrics | **OFF by default** (opt-in) |
| `api.listenbrainz.org` | Listen scrobbling | **OFF by default** (opt-in) |

</details>

<details id="development">
<summary><strong>Development, Testing & Validation</strong></summary>

```bash
# Run the full unit, security, core-isolation, and GTK4 UI smoke test suite
.venv/bin/pytest tests/ -v

# Recompile GResources / GSettings schemas and validate desktop & AppStream metainfo
meson setup build --wipe && meson compile -C build
meson test -C build --print-errorlogs
```

</details>

---

## Contributing & License

Created by **Aayush Chauhan** — [github.com/aayush010904/cadence](https://github.com/aayush010904/cadence).

Bug reports, feature ideas, and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md) before opening a PR.

Cadence is free software licensed under the **GNU General Public License v3.0 or later** (`GPL-3.0-or-later`). See [LICENSE](LICENSE).
