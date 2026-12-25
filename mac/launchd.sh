# SPDX-License-Identifier: GPL-3.0-only
# Stops and starts a LaunchAgent. install.sh and install-sensors.sh set LABEL and PLIST and read this file in.

# launchd answers `bootout` while the old program is still ending, and refuses to start the agent again until it is
# gone: "Bootstrap failed: 5: Input/output error". It kills a program that has not ended after 5 seconds. The 20 here
# leave room for a macOS that allows more, and the wait is over as soon as the program is gone.
stop_agent() {
  local tries=0
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  while launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 && [ "$tries" -lt 100 ]; do
    sleep 0.2
    tries=$((tries + 1))
  done
}

start_agent() {
  if ! launchctl bootstrap "gui/$(id -u)" "$PLIST"; then
    echo "macOS did not start $LABEL, and it is not running now. Run this script again."; exit 1
  fi
}
