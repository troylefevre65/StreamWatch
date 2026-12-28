#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-only
# Installs the StreamWatch collector on the macOS appliance.
# Usage:  ./install.sh                              # collector only
#         ./install.sh "ssh-ed25519 AAAA... streamwatch-agent"   # also authorize the LLM box's key
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/streamwatch"
LABEL="com.streamwatch.collector"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PY=/usr/bin/python3
. "$SRC/launchd.sh"

if ! "$PY" -c 'import sqlite3' 2>/dev/null; then
  echo "python3 is not available. Run: xcode-select --install   (then re-run this script)"; exit 1
fi

mkdir -p "$DEST" "$HOME/Library/LaunchAgents"
install -m 0644 "$SRC/masters.py" "$DEST/masters.py"
install -m 0755 "$SRC/collector.py" "$DEST/collector.py"
install -m 0755 "$SRC/readonly_gate.py" "$DEST/readonly_gate.py"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PY</string><string>$DEST/collector.py</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>$DEST/collector.out.log</string>
  <key>StandardErrorPath</key><string>$DEST/collector.err.log</string>
</dict>
</plist>
EOF

stop_agent
start_agent
echo "Collector installed and started ($PLIST)."

# Link the RateCue CLI so the gate can run its read-only subcommands (menu-status, log-format, ...).
# Override the search with RATECUE_BIN=/path/to/RateCue.app/Contents/MacOS/RateCue ./install.sh
for candidate in "${RATECUE_BIN:-}" /Applications/RateCue.app/Contents/MacOS/RateCue \
                 "$HOME/Applications/RateCue.app/Contents/MacOS/RateCue" \
                 "$HOME/RateCue/dist/RateCue.app/Contents/MacOS/RateCue"; do
  if [ -n "$candidate" ] && [ -x "$candidate" ]; then
    ln -sfn "$candidate" "$DEST/ratecue"
    echo "Linked RateCue CLI: $candidate"
    break
  fi
done
[ -e "$DEST/ratecue" ] || echo "RateCue CLI not found; set RATECUE_BIN=... and re-run to enable the agent's ratecue commands."

if [ "${1:-}" != "" ]; then
  "$SRC/authorize-key.sh" "$DEST" "$PY" "$1"
fi

cat <<'EOF'

Next steps on the Mac:
  1. System Settings > General > Sharing > Remote Login: ON (if you authorized the agent key).
  2. Play something in Music. On first run macOS asks to let python3/osascript control "Music" -> Allow.
     (If you miss it: System Settings > Privacy & Security > Automation.)
  3. Run RateCue with "Monitor Apple Music" on, so its displayed depth is recorded next to the decoder log.
  4. Check data is arriving:
       sqlite3 ~/streamwatch/streamwatch.db "SELECT started_local, decoder_rate_hz, decoder_bit_depth, ratecue_rate_hz,
         ratecue_depth, ratecue_rate_vs_decoder, ratecue_vs_decoder FROM track_formats ORDER BY playback_id DESC LIMIT 5;"
       sqlite3 ~/streamwatch/streamwatch.db "SELECT * FROM collector_health ORDER BY ts DESC LIMIT 10;"
EOF
