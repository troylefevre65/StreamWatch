#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-only
# Builds and installs the optional DAC sensors on the macOS appliance: a camera on the DAC's lights and a
# microphone for its relay. The collector has to be installed first.
# Usage:  ./install-sensors.sh devices         # list the identifiers a profile needs; installs nothing
#         ./install-sensors.sh my-dac.json     # check that profile, install the sensors with it and start them
#         ./install-sensors.sh remove          # stop and delete the sensors; the profile and the rows stay
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/streamwatch"
LABEL="com.streamwatch.sensors"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
NAME="StreamWatchSensors.app"
PROFILE="$DEST/sensors.json"

if [ $# -ne 1 ]; then
  sed -n '5,7s/^# *//p' "$0"; exit 2
fi

if [ "$1" = remove ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -rf "$PLIST" "${DEST:?}/$NAME"
  echo "Sensors removed. The profile, $PROFILE, and the recorded checks are kept."
  exit 0
fi

if ! xcode-select -p >/dev/null 2>&1; then
  echo "The Swift compiler is not available. Run: xcode-select --install   (then re-run this script)"; exit 1
fi

# macOS asks for the camera and the microphone in the name of a program that says why it wants them. The collector's
# Python cannot, so the sensors are a program of their own.
BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT
APP="$BUILD/$NAME"
mkdir -p "$APP/Contents/MacOS"
cp "$SRC/sensors/Info.plist" "$APP/Contents/Info.plist"
swiftc -O "$SRC"/sensors/*.swift -o "$APP/Contents/MacOS/streamwatch-sensors"
codesign --force --sign - "$APP" 2>/dev/null

if [ "$1" = devices ]; then
  "$APP/Contents/MacOS/streamwatch-sensors" devices
  exit 0
fi

"$APP/Contents/MacOS/streamwatch-sensors" check "$1"
if ! sqlite3 -readonly "$DEST/streamwatch.db" "SELECT count(*) FROM dac_checks" >/dev/null 2>&1; then
  echo "The collector is not installed, or is older than the sensors. Run $SRC/install.sh first."; exit 1
fi

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -rf "${DEST:?}/$NAME"
cp -R "$APP" "$DEST/$NAME"
# The profile names this Mac's devices, so only its owner can read it.
[ "$1" -ef "$PROFILE" ] || install -m 0600 "$1" "$PROFILE"

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$DEST/$NAME/Contents/MacOS/streamwatch-sensors</string><string>watch</string>
    <string>$PROFILE</string><string>$DEST/streamwatch.db</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardErrorPath</key><string>$DEST/sensors.err.log</string>
</dict>
</plist>
EOF
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Sensors installed and started ($PLIST)."
echo "When the DAC is connected, macOS asks to let StreamWatch Sensors use the camera and the microphone. Allow both."
