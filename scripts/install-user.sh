#!/usr/bin/env bash
set -euo pipefail

APP_ID="io.github.cadence_music.Cadence"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

LOCAL_BIN="${XDG_BIN_HOME:-$HOME/.local/bin}"
LOCAL_DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
APP_DATA="$LOCAL_DATA/cadence"
APPS_DIR="$LOCAL_DATA/applications"
ICONS_DIR="$LOCAL_DATA/icons/hicolor/scalable/apps"
SCHEMAS_DIR="$LOCAL_DATA/glib-2.0/schemas"

echo "==> Setting up Python virtual environment (.venv)..."
if [[ ! -d ".venv" ]]; then
  python3 -m venv --system-site-packages .venv
  .venv/bin/pip install --upgrade pip
fi
.venv/bin/pip install -q ytmusicapi yt-dlp requests secretstorage

echo "==> Installing icons, GSettings schema, GResource, and desktop entry..."
mkdir -p "$LOCAL_BIN" "$APP_DATA" "$APPS_DIR" "$ICONS_DIR" "$SCHEMAS_DIR"

# Compile GResource directly (no Meson required for end users)
glib-compile-resources \
  --sourcedir="$ROOT_DIR/data" \
  --target="$APP_DATA/cadence.gresource" \
  "$ROOT_DIR/data/cadence.gresource.xml"

# Install and compile GSettings schema
cp "$ROOT_DIR/data/$APP_ID.gschema.xml" "$SCHEMAS_DIR/$APP_ID.gschema.xml"
glib-compile-schemas "$SCHEMAS_DIR"

# Install scalable SVG app icon
cp "$ROOT_DIR/data/icons/hicolor/scalable/apps/$APP_ID.svg" "$ICONS_DIR/$APP_ID.svg"

# Create launcher binary in ~/.local/bin/cadence
cat > "$LOCAL_BIN/cadence" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="$ROOT_DIR\${PYTHONPATH:+:\$PYTHONPATH}"
export GSETTINGS_SCHEMA_DIR="$SCHEMAS_DIR\${GSETTINGS_SCHEMA_DIR:+:\$GSETTINGS_SCHEMA_DIR}"
export CADENCE_GRESOURCE_PATH="$APP_DATA/cadence.gresource"
exec "$ROOT_DIR/.venv/bin/python" -m cadence "\$@"
EOF
chmod +x "$LOCAL_BIN/cadence"

# Install .desktop entry so Cadence appears in the system App Menu with its icon
sed \
  -e "s|@APP_ID@|$APP_ID|g" \
  -e "s|^Exec=cadence$|Exec=$LOCAL_BIN/cadence|g" \
  "$ROOT_DIR/data/$APP_ID.desktop.in" > "$APPS_DIR/$APP_ID.desktop"

# Refresh desktop & icon caches when tools are available
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q "$APPS_DIR" || true
fi
if command -v gtk4-update-icon-cache >/dev/null 2>&1; then
  gtk4-update-icon-cache -q -t -f "$LOCAL_DATA/icons/hicolor" || true
elif command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q -t -f "$LOCAL_DATA/icons/hicolor" || true
fi

echo "==> Cadence installed! Launch it from your App Menu or run: $LOCAL_BIN/cadence"
