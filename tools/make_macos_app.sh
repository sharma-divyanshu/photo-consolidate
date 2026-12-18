#!/bin/sh
# tools/make_macos_app.sh - wrap the app in a .app bundle so it gets an icon.
#
# macOS takes a Dock and Finder icon from an application bundle, never from a
# .command file, so "Simple Photo Manager.app" exists purely to carry the artwork and
# hand straight back to PhotoLibrary.command - the launch logic stays in one
# place.
#
#   sh tools/make_macos_app.sh            build beside the project
#   sh tools/make_macos_app.sh ~/Desktop  build somewhere else
#
# Run tools/make_icons.py first if assets/PhotoLibrary.icns is missing.
set -e

ROOT=$(cd "$(dirname "$0")/.." && pwd)
DEST=${1:-$ROOT}
APP="$DEST/Simple Photo Manager.app"

[ -f "$ROOT/assets/PhotoLibrary.icns" ] || {
  echo "assets/PhotoLibrary.icns is missing - run: python3 tools/make_icons.py" >&2
  exit 1
}

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$ROOT/assets/PhotoLibrary.icns" "$APP/Contents/Resources/PhotoLibrary.icns"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>              <string>Simple Photo Manager</string>
  <key>CFBundleDisplayName</key>       <string>Simple Photo Manager</string>
  <key>CFBundleExecutable</key>        <string>PhotoLibrary</string>
  <key>CFBundleIdentifier</key>        <string>local.photo-consolidate</string>
  <key>CFBundleIconFile</key>          <string>PhotoLibrary</string>
  <key>CFBundlePackageType</key>       <string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>NSHighResolutionCapable</key>   <true/>
  <!-- The window is the web view, so no menu bar or startup splash is wanted. -->
  <key>LSUIElement</key>               <false/>
</dict>
</plist>
PLIST

# The project path is baked in rather than derived from the bundle's location,
# so the .app keeps working after someone drags it to /Applications.
cat > "$APP/Contents/MacOS/PhotoLibrary" <<LAUNCH
#!/bin/sh
cd "$ROOT" || exit 1
exec ./PhotoLibrary.command "\$@"
LAUNCH
chmod +x "$APP/Contents/MacOS/PhotoLibrary"

# Finder caches bundle icons aggressively; touching the bundle invalidates it.
touch "$APP"
echo "built $APP"
