#!/usr/bin/env bash
set -euo pipefail

APP_ID="io.github.cadence_music.Cadence"
LOCAL_BIN="${XDG_BIN_HOME:-$HOME/.local/bin}"
LOCAL_DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
APPS_DIR="$LOCAL_DATA/applications"
ICONS_DIR="$LOCAL_DATA/icons/hicolor/scalable/apps"
SCHEMAS_DIR="$LOCAL_DATA/glib-2.0/schemas"

rm -f \
  "$LOCAL_BIN/cadence" \
  "$APPS_DIR/$APP_ID.desktop" \
  "$ICONS_DIR/$APP_ID.svg" \
  "$SCHEMAS_DIR/$APP_ID.gschema.xml" \
  "$LOCAL_DATA/cadence/cadence.gresource"

if [[ -d "$SCHEMAS_DIR" ]] && command -v glib-compile-schemas >/dev/null 2>&1; then
  glib-compile-schemas "$SCHEMAS_DIR" || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q "$APPS_DIR" || true
fi
if command -v gtk4-update-icon-cache >/dev/null 2>&1; then
  gtk4-update-icon-cache -q -t -f "$LOCAL_DATA/icons/hicolor" || true
elif command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q -t -f "$LOCAL_DATA/icons/hicolor" || true
fi

echo "==> Cadence uninstalled from user menu. Your offline downloads in $LOCAL_DATA/cadence were preserved."
