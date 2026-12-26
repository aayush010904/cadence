# Contributing to Cadence

Thank you for helping improve **Cadence**! Whether you're testing on a new Linux desktop, reporting a bug, or submitting a pull request, this guide covers how to get started.

## Development Setup

1. Install the GTK4, Libadwaita, GStreamer, `libsecret`, `libportal`, and `meson` system packages listed in [README.md](README.md#1-install-system-dependencies).
2. Run the local dev script to bootstrap `.venv` (`--system-site-packages`) and launch Cadence:
   ```bash
   ./scripts/dev-run.sh
   ```
3. Run the automated test suite:
   ```bash
   .venv/bin/pytest tests/ -v
   ```
4. Validate Meson build, desktop entry, and AppStream metadata:
   ```bash
   meson setup build --wipe && meson compile -C build
   meson test -C build --verbose
   ```

## Packaging & Releases

The [`Packages`](.github/workflows/packages.yml) workflow builds the Flatpak bundle and AppImage, for x86_64 and aarch64, on every pull request and push to `main`; download them from the run's **Artifacts**. Publishing a GitHub release builds them from its tag and attaches all four files, plus `SHA256SUMS`, to that release. If an aarch64 build fails, the release still gets the x86_64 packages.

To build the AppImage locally, see the `podman` commands at the top of [`build-aux/appimage/build.sh`](build-aux/appimage/build.sh) and [`smoke-test.sh`](build-aux/appimage/smoke-test.sh).

## Architecture & Coding Guidelines

- **Pure Python Core (`cadence/core/`):** Never import `Gtk`, `Adw`, `Gdk`, or `Gsk` in `cadence/core/`. Core logic must remain 100% headlessly unit-testable (enforced by `tests/test_core_isolation.py`).
- **Non-Blocking UI:** Never run network calls, `yt-dlp`, or blocking disk I/O on the GTK main thread. Offload work through `WorkerPool` and marshal UI updates via `GLib.idle_add`.
- **Simplicity First:** Keep changes focused, minimal, and surgical. Avoid speculative abstractions or unrelated refactors.
- **Conventional Commits:** Prefix commit messages with `feat:`, `fix:`, `refactor:`, `docs:`, or `test:`.

## Non-Negotiable Privacy & Security Invariants

Every pull request must preserve these invariants (verified by `tests/test_security_and_adversarial_regression.py`):

1. **Zero Telemetry:** No analytics, crash reporters, or unsolicited outbound network requests.
2. **Opt-In Third Parties:** Non-YouTube services (such as LRCLIB and ListenBrainz) must default to **OFF** in GSettings and make zero network requests when disabled.
3. **Hardened Local Storage:** XDG directories must use mode `0700` and local data/credential/cache files must use mode `0600`.
4. **No Leaked Secrets:** Never log cookies, `Authorization` headers, `SAPISIDHASH`, or user tokens. Ephemeral `yt-dlp` cookie files must always be unlinked in `finally:`.
5. **No Ad-Bypass / Paywall Circumvention:** Pull requests adding ad-stripping or paywall-bypass features will not be accepted.

## Testing Checklist for Reviewers & Testers

When testing a release or PR (especially on KDE, Hyprland, Sway, XFCE, or non-Fedora distros), please verify:

- [ ] `./scripts/install-user.sh` installs the launcher and **Cadence** appears in the App Menu with its icon.
- [ ] Window controls (**Minimize / Maximize / Close**), **Back button**, and **resizable side panels** work smoothly.
- [ ] **Sign in with YouTube Music** opens your default browser and **Connect Account** imports your session cleanly.
- [ ] **Search**, **Home**, **Explore**, and **Library** views load promptly without freezing.
- [ ] Playing tracks advances cleanly from song 1 → song 2 without stopping, and expanding/collapsing the **Now Playing** view preserves layout and controls.
- [ ] MPRIS2 media keys / `playerctl` controls work as expected.
