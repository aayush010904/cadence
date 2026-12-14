#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ ! -d ".venv" ]]; then
  python3 -m venv --system-site-packages .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install ytmusicapi yt-dlp requests secretstorage pytest
elif ! .venv/bin/python -c "import secretstorage" >/dev/null 2>&1; then
  .venv/bin/pip install -q secretstorage || true
fi

if [[ ! -f "build/build.ninja" ]]; then
  meson setup build
fi

meson compile -C build

export GSETTINGS_SCHEMA_DIR="$ROOT_DIR/build/data"
export CADENCE_GRESOURCE_PATH="$ROOT_DIR/build/data/cadence.gresource"

exec "$ROOT_DIR/.venv/bin/python" -m cadence "$@"
