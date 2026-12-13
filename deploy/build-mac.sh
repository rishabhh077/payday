#!/bin/sh
# Builds dist/PayDay.app (and dist/PayDay-mac.zip to publish). Needs a Mac with Xcode or its command line tools.
# VERSION=1.2 deploy/build-mac.sh sets the version number.
set -eu
cd "$(dirname "$0")/.."
APP=dist/PayDay.app
rm -rf "$APP" dist/PayDay-mac.zip build/mac
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" build/mac/PayDay.iconset

for arch in arm64 x86_64; do  # Apple silicon and Intel
  swiftc -O -runtime-compatibility-version none -target "$arch-apple-macos12" mac/PayDay.swift -o "build/mac/PayDay-$arch"
done
lipo -create build/mac/PayDay-arm64 build/mac/PayDay-x86_64 -output "$APP/Contents/MacOS/PayDay"

for size in 16 32 128 256 512; do
  sips -z $size $size static/icons/icon-512.png --out "build/mac/PayDay.iconset/icon_${size}x${size}.png" >/dev/null
  double=$((size * 2))
  [ $double -le 512 ] && sips -z $double $double static/icons/icon-512.png --out "build/mac/PayDay.iconset/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns build/mac/PayDay.iconset -o "$APP/Contents/Resources/PayDay.icns"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>PayDay</string>
  <key>CFBundleIdentifier</key><string>io.github.rishabhh077.payday</string>
  <key>CFBundleExecutable</key><string>PayDay</string>
  <key>CFBundleIconFile</key><string>PayDay</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>${VERSION:-1.0}</string>
  <key>CFBundleVersion</key><string>${VERSION:-1.0}</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict></plist>
PLIST

codesign --force --sign - "$APP"  # ad hoc: not notarised, so the first open needs "Open Anyway"
ditto -c -k --keepParent "$APP" dist/PayDay-mac.zip
echo "Built $APP and dist/PayDay-mac.zip"
