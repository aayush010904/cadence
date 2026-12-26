#!/usr/bin/env bash
# Build the Cadence AppImage. Run as root in a throwaway Arch Linux container:
#
#   podman run --rm -v "$PWD:/src:ro" -v "$PWD/dist:/out" \
#     docker.io/library/archlinux:latest /src/build-aux/appimage/build.sh
#
# Cadence needs libadwaita 1.8+, which most stable distros do not ship yet.
# quick-sharun bundles GTK, GStreamer, Python *and* glibc, so the result also
# runs on distros older than the build container.
set -euo pipefail

if [[ ! -f /etc/arch-release || ! -f /run/.containerenv && ! -f /.dockerenv ]]; then
  echo "This script installs system packages; run it in an Arch Linux container." >&2
  exit 1
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT_DIR="${OUT_DIR:-/out}"
WORK_DIR="$(mktemp -d)"
APP_ID="io.github.cadence_music.Cadence"

# Pinned so an upstream change cannot silently alter release builds.
QUICK_SHARUN_COMMIT="de665cabb405dcbd7bea69933696d332d88fb641"
QUICK_SHARUN_SHA256="262b260e78d9636ba48a4d932048c669e433d21be23a0b1dbb884ae561380ec6"

echo "==> Installing build and runtime dependencies..."
pacman -Syu --noconfirm --needed \
  base-devel dbus git meson patchelf strace wget xorg-server-xvfb \
  appstream desktop-file-utils \
  adwaita-icon-theme adwaita-icon-theme-legacy gtk4 libadwaita librsvg libsecret libportal-gtk4 glib-networking \
  gstreamer gst-plugins-base gst-plugins-good gst-plugins-bad gst-libav \
  gst-plugin-pipewire \
  python python-pip python-gobject python-cairo python-pillow python-requests \
  python-secretstorage

pip install --break-system-packages --root-user-action=ignore --prefix=/usr \
  ytmusicapi "yt-dlp[default]"

echo "==> Installing Cadence into /usr..."
meson setup "$WORK_DIR/build" "$SRC_DIR" --prefix=/usr
meson install -C "$WORK_DIR/build"

echo "==> Bundling..."
cd "$WORK_DIR"
wget -q --tries=3 --waitretry=2 --retry-connrefused \
  "https://raw.githubusercontent.com/pkgforge-dev/Anylinux-AppImages/$QUICK_SHARUN_COMMIT/useful-tools/quick-sharun.sh"
echo "$QUICK_SHARUN_SHA256  quick-sharun.sh" | sha256sum -c -
chmod +x quick-sharun.sh

VERSION="$(sed -n "s/^  version: '\(.*\)',/\1/p" "$SRC_DIR/meson.build")"
ARCH="$(uname -m)"
export VERSION ARCH
export CI=1 # lets quick-sharun drop unneeded GStreamer plugins from the container
export APPDIR="$WORK_DIR/AppDir"
export OUTPATH="$WORK_DIR/dist"
export DESKTOP="/usr/share/applications/$APP_ID.desktop"
export ICON="/usr/share/icons/hicolor/scalable/apps/$APP_ID.svg"
export STARTUPWMCLASS="$APP_ID"
export DEPLOY_PYTHON=1
export DEPLOY_GTK=1
export GTK_DIR=gtk-4.0
export DEPLOY_GSTREAMER=1
export DEPLOY_PIPEWIRE=1
export DEPLOY_PULSE=1
export USE_HOST_DRIVERS=1 # GTK falls back to software rendering without them

# Modules and typelib-backed libraries that are only loaded at runtime.
PY_DYNLOAD="$(python -c 'import sysconfig; print(sysconfig.get_config_var("DESTSHARED"))')"
./quick-sharun.sh /usr/bin/cadence \
  "$PY_DYNLOAD"/_ssl.*.so "$PY_DYNLOAD"/_hashlib.*.so "$PY_DYNLOAD"/_sqlite3.*.so \
  /usr/lib/libsecret-1.so* /usr/lib/libportal*.so* \
  /usr/lib/gio/modules/libgiognutls.so

cp -r /usr/share/cadence "$APPDIR/share/"
# quick-sharun only copies hicolor; without Adwaita, icons break outside GNOME.
cp -r /usr/share/icons/Adwaita* "$APPDIR/share/icons/"
# ${SHARUN_DIR} is expanded by the AppImage at launch.
echo 'CADENCE_GRESOURCE_PATH=${SHARUN_DIR}/share/cadence/cadence.gresource' >> "$APPDIR/.env"
# Prevent host GTK2/GTK3 theme overrides from clashing with bundled libadwaita.
echo 'GTK_THEME=' >> "$APPDIR/.env"
echo 'GTK_MODULES=' >> "$APPDIR/.env"

./quick-sharun.sh --make-appimage
mkdir -p "$OUT_DIR"
cp -v "$OUTPATH"/*.AppImage "$OUT_DIR/Cadence-$ARCH.AppImage"
