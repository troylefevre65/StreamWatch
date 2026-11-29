#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-only
# Install an LLM-box public key behind StreamWatch's forced read-only command.
set -euo pipefail

DEST="${1:?usage: authorize-key.sh DEST PYTHON PUBLIC_KEY}"
PY="${2:?usage: authorize-key.sh DEST PYTHON PUBLIC_KEY}"
KEY="${3:?usage: authorize-key.sh DEST PYTHON PUBLIC_KEY}"

case "$KEY" in
  *$'\n'*) echo "Agent key must be a single line." >&2; exit 1 ;;
esac
read -r KEY_TYPE KEY_BLOB _ <<< "$KEY"
if [ -z "${KEY_TYPE:-}" ] || [ -z "${KEY_BLOB:-}" ] || [[ ! "$KEY_TYPE" =~ ^(ssh-|ecdsa-|sk-) ]]; then
  echo "Invalid agent public key." >&2
  exit 1
fi
KEY_FILE="$(mktemp)"
UPDATED=""
trap 'rm -f "$KEY_FILE" "${UPDATED:-}"' EXIT
printf '%s %s\n' "$KEY_TYPE" "$KEY_BLOB" > "$KEY_FILE"
/usr/bin/ssh-keygen -l -f "$KEY_FILE" >/dev/null || {
  echo "Invalid agent public key." >&2
  exit 1
}

mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
touch "$HOME/.ssh/authorized_keys" && chmod 600 "$HOME/.ssh/authorized_keys"
GATE_COMMAND="$("$PY" - "$PY" "$DEST/readonly_gate.py" <<'PY'
import shlex
import sys
print(" ".join(shlex.quote(value) for value in sys.argv[1:]))
PY
)"
KEYLINE="command=\"$GATE_COMMAND\",restrict $KEY_TYPE $KEY_BLOB streamwatch-agent"
UPDATED="$(mktemp "$HOME/.ssh/.authorized_keys.XXXXXX")"
awk -v blob="$KEY_BLOB" 'index($0, blob) == 0' "$HOME/.ssh/authorized_keys" > "$UPDATED"
printf '%s\n' "$KEYLINE" >> "$UPDATED"
chmod 600 "$UPDATED"
mv "$UPDATED" "$HOME/.ssh/authorized_keys"
UPDATED=""
echo "Installed the agent key with the forced read-only gate."
