#!/bin/sh
# Builds dist/PayDay.app, the menu bar app (see "Desktop app (Mac)" in the README). Run from anywhere on a Mac.
# Prefers Python 3.13 (what the server and CI use); falls back to python3.
set -eu
cd "$(dirname "$0")/.."
PY=$(command -v python3.13 || command -v python3)
[ -d .venv-desktop ] || "$PY" -m venv .venv-desktop
.venv-desktop/bin/pip install -q -r requirements.txt -r requirements-desktop.txt
rm -rf build dist PayDay.spec
.venv-desktop/bin/pyinstaller --noconfirm --windowed --name PayDay \
  --osx-bundle-identifier local.payday.desktop \
  --add-data templates:templates --add-data static:static \
  --add-data schema.sql:. --add-data schema_pg.sql:. \
  --collect-all tzdata --collect-all psycopg --collect-all psycopg_binary \
  --exclude-module gunicorn \
  desktop.py
# Menu bar only, no Dock icon. Editing the plist breaks the signature, so sign the app again (ad hoc).
/usr/libexec/PlistBuddy -c "Add :LSUIElement bool true" dist/PayDay.app/Contents/Info.plist
codesign --force --deep --sign - dist/PayDay.app
rm -f PayDay.spec
echo "Built dist/PayDay.app"
