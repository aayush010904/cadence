#!/usr/bin/env bash
# Check that a Cadence AppImage is self-contained. Run in a clean Debian
# container, which has no GTK, GStreamer or Python to hide a missing file.
# Only CA certificates are expected from the host.
#
#   podman run --rm -v "$PWD:/src:ro" docker.io/library/debian:stable-slim \
#     /src/build-aux/appimage/smoke-test.sh /src/dist/Cadence-x86_64.AppImage
set -euo pipefail

APPIMAGE="$(realpath "$1")"
WORK_DIR="$(mktemp -d)"
cd "$WORK_DIR"

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -qq -y --no-install-recommends \
  ca-certificates dbus xauth xvfb >/dev/null

export APPIMAGE_EXTRACT_AND_RUN=1 # no FUSE in containers

echo "==> Checking bundled modules and GStreamer plugins..."
cat > check.py <<'PY'
import sqlite3, ssl  # noqa: F401
import gi

for name, version in {
    "Gtk": "4.0", "Adw": "1", "Gst": "1.0", "Secret": "1", "Xdp": "1.0", "XdpGtk4": "1.0",
}.items():
    gi.require_version(name, version)
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gst, Gtk, Secret, Xdp, XdpGtk4  # noqa: F401
import requests, secretstorage, yt_dlp, ytmusicapi  # noqa: F401

assert hasattr(Adw, "ShortcutsDialog"), "libadwaita is older than 1.8"
assert Gio.TlsBackend.get_default().supports_tls(), "no GIO TLS backend"

Gtk.init()
# Unlike has_icon(), get_icon_names() waits for the theme to finish loading.
icons = Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).get_icon_names()
for icon in ("go-home-symbolic", "media-skip-forward-symbolic"):
    assert icon in icons, f"missing icon: {icon}"

Gst.init(None)
missing = [
    e for e in (
        "playbin3", "souphttpsrc", "matroskademux", "qtdemux", "opusdec", "avdec_aac",
        "audioconvert", "audioresample", "autoaudiosink", "pulsesink", "pipewiresink",
    ) if Gst.ElementFactory.find(e) is None
]
assert not missing, f"missing GStreamer elements: {missing}"

# HTTPS through GStreamer exercises libsoup, the TLS module and the CA bundle.
pipeline = Gst.parse_launch("souphttpsrc location=https://github.com/robots.txt ! fakesink")
pipeline.set_state(Gst.State.PLAYING)
msg = pipeline.get_bus().timed_pop_filtered(
    30 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR
)
pipeline.set_state(Gst.State.NULL)
assert msg is not None, "HTTPS fetch timed out"
assert msg.type == Gst.MessageType.EOS, msg.parse_error()

# Cover art: JPEG decoding goes through separate image loader processes.
jpeg = requests.get("https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg", timeout=30)
jpeg.raise_for_status()
with open("cover.jpg", "wb") as f:
    f.write(jpeg.content)
assert GdkPixbuf.Pixbuf.new_from_file("cover.jpg").get_width() == 480
print("OK")
PY
xvfb-run -a "$APPIMAGE" python3 check.py # AppRun runs bundled binaries by name

echo "==> Launching the app..."
status=0
timeout 20 dbus-run-session -- \
  xvfb-run -a "$APPIMAGE" >app.log 2>&1 || status=$?
cat app.log
if [[ "$status" -ne 124 ]]; then # 124: still running when the timeout hit
  echo "Cadence exited early with status $status" >&2
  exit 1
fi
if grep -qE "Traceback|schema .* not found|cannot open shared object" app.log; then
  echo "Cadence logged startup errors" >&2
  exit 1
fi
echo "==> Smoke test passed"
