#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Provisions the dedicated Linux model host for StreamWatch.
# Run from the llm-box folder: sudo MAC_SSH=<mac-user>@<mac-host> LAN_CIDR=<operator-lan-cidr> ./provision.sh
# Re-run after the reboot that follows the NVIDIA driver install. The script is safe to run repeatedly.
set -euo pipefail

MODEL="${MODEL:-qwen3:14b}"
CONTEXT_LENGTH="${CONTEXT_LENGTH:-16384}"
LAN_CIDR="${LAN_CIDR:-}"          # operator-supplied trusted LAN CIDR (empty = skip firewall)
OLLAMA_BIND="${OLLAMA_BIND:-127.0.0.1:11434}"
MAC_SSH="${MAC_SSH:-}"            # user@host of the collection appliance (set later in agent.env if needed)
OLLAMA_INSTALLER_PATH="${OLLAMA_INSTALLER_PATH:-}"
OLLAMA_INSTALLER_SHA256="${OLLAMA_INSTALLER_SHA256:-}"
APP=/opt/streamwatch
SRC="$(cd "$(dirname "$0")" && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo."; exit 1; }

echo "== Packages"
apt-get update -y
apt-get install -y ubuntu-drivers-common python3-venv python3-pip sqlite3 openssh-client curl ufw git

echo "== NVIDIA driver"
if ! nvidia-smi >/dev/null 2>&1; then
  ubuntu-drivers install
  echo; echo "NVIDIA driver installed. Reboot (sudo reboot), then run this script again."; exit 0
fi
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader

echo "== Ollama"
if ! command -v ollama >/dev/null 2>&1; then
  [ -n "$OLLAMA_INSTALLER_PATH" ] && [ -n "$OLLAMA_INSTALLER_SHA256" ] || {
    echo "Ollama is not installed. Install the OS package first, or set both"
    echo "OLLAMA_INSTALLER_PATH and OLLAMA_INSTALLER_SHA256 for a reviewed installer."
    exit 1
  }
  printf '%s' "$OLLAMA_INSTALLER_SHA256" | grep -Eq '^[0-9a-fA-F]{64}$' || {
    echo "OLLAMA_INSTALLER_SHA256 must be a 64-character SHA-256 digest."; exit 1;
  }
  installer="$(mktemp)"
  trap 'rm -f "$installer"' EXIT
  install -m 0600 "$OLLAMA_INSTALLER_PATH" "$installer"
  actual_digest="$(sha256sum "$installer" | cut -d' ' -f1)"
  [ "$actual_digest" = "${OLLAMA_INSTALLER_SHA256,,}" ] || {
    echo "Ollama installer SHA-256 mismatch."; exit 1;
  }
  sh "$installer"
  rm -f "$installer"
  trap - EXIT
fi
mkdir -p /etc/systemd/system/ollama.service.d
cat > /etc/systemd/system/ollama.service.d/streamwatch.conf <<EOF
[Service]
Environment="OLLAMA_HOST=${OLLAMA_BIND}"
Environment="OLLAMA_FLASH_ATTENTION=1"
Environment="OLLAMA_KV_CACHE_TYPE=q8_0"
Environment="OLLAMA_CONTEXT_LENGTH=${CONTEXT_LENGTH}"
Environment="OLLAMA_KEEP_ALIVE=-1"
Environment="OLLAMA_NUM_PARALLEL=1"
EOF
systemctl daemon-reload
systemctl enable --now ollama
systemctl restart ollama
for _ in $(seq 1 30); do curl -sf http://127.0.0.1:11434/api/version >/dev/null && break; sleep 2; done
ollama pull "$MODEL"

echo "== Agent"
id streamwatch >/dev/null 2>&1 || useradd --system --create-home --home-dir "$APP" --shell /usr/sbin/nologin streamwatch
install -d -o streamwatch -g streamwatch -m 0750 "$APP" "$APP/.ssh" "$APP/repos" "$APP/proposals"
install -o streamwatch -g streamwatch -m 0644 "$SRC/agent.py" "$SRC/requirements.txt" "$APP/"
sudo -u streamwatch python3 -m venv "$APP/venv"
sudo -u streamwatch "$APP/venv/bin/pip" install --quiet --upgrade pip
sudo -u streamwatch "$APP/venv/bin/pip" install --quiet -r "$APP/requirements.txt"
[ -f "$APP/.ssh/id_ed25519" ] || sudo -u streamwatch ssh-keygen -q -t ed25519 -N "" -C streamwatch-agent -f "$APP/.ssh/id_ed25519"

mkdir -p /etc/streamwatch
if [ ! -f /etc/streamwatch/agent.env ]; then
  cat > /etc/streamwatch/agent.env <<EOF
LLM_BASE_URL=http://127.0.0.1:11434/v1
LLM_MODEL=${MODEL}
MAC_SSH=${MAC_SSH}
MAC_SSH_KEY=${APP}/.ssh/id_ed25519
AGENT_DB=${APP}/agent.db
REPORT_PATH=${APP}/report.md
MAX_STEPS=12
CONTEXT_CHAR_BUDGET=32000
SEARCH_FALLBACK=none
SEARCH_MIN_INTERVAL=20
CYCLE_PAUSE=30
IDLE_PAUSE=900
# Set to 1 to disable optional model "thinking" (faster cycles, shallower reasoning)
NO_THINK=0
EOF
fi
chmod 0640 /etc/streamwatch/agent.env
chgrp streamwatch /etc/streamwatch/agent.env
# Settings added in later versions are appended without touching existing values.
add_setting() { grep -q "^$1=" /etc/streamwatch/agent.env || echo "$1=$2" >> /etc/streamwatch/agent.env; }
add_setting RATECUE_REPO troylefevre65/RateCue
add_setting WATCH_REPOS troylefevre65/RateCue,vincentneo/LosslessSwitcher
add_setting REPOS_DIR "${APP}/repos"
add_setting PROPOSALS_DIR "${APP}/proposals"
add_setting REPO_REFRESH 3600
add_setting GITHUB_MIN_INTERVAL 7
# Fine-grained GitHub token with "Public repositories (read-only)" access; needed for GitHub code search.
add_setting GITHUB_TOKEN ""

cat > /etc/systemd/system/streamwatch-agent.service <<EOF
[Unit]
Description=StreamWatch Apple Music research agent
After=network-online.target ollama.service
Wants=network-online.target ollama.service

[Service]
User=streamwatch
Group=streamwatch
WorkingDirectory=${APP}
EnvironmentFile=/etc/streamwatch/agent.env
ExecStart=${APP}/venv/bin/python ${APP}/agent.py
Restart=always
RestartSec=30
# The agent exits with this status when its model has answered nothing for LLM_SILENCE_LIMIT. It then stays stopped.
RestartPreventExitStatus=69
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=${APP}
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload

echo "== Firewall"
if [ -n "$LAN_CIDR" ]; then
  ufw allow from "$LAN_CIDR" to any port 22 proto tcp
  ufw --force enable
else
  echo "LAN_CIDR not set; firewall unchanged. Ollama is bound to ${OLLAMA_BIND}."
fi

echo "== Power"
systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target >/dev/null

cat <<EOF

Done. Remaining steps:
 1. On the collection appliance, run:  ./install.sh "$(cat "$APP/.ssh/id_ed25519.pub")"
 2. Test from this box:
      sudo -u streamwatch ssh -i $APP/.ssh/id_ed25519 -o StrictHostKeyChecking=accept-new \${MAC_SSH:-user@mac} \$(echo '{"op":"ping"}' | base64)
 3. Set MAC_SSH in /etc/streamwatch/agent.env if it is empty. For GitHub code search, also set GITHUB_TOKEN
    (github.com/settings/personal-access-tokens: fine-grained, "Public repositories (read-only)"). Then:
      sudo systemctl enable --now streamwatch-agent
      journalctl -u streamwatch-agent -f
      less $APP/report.md
      ls $APP/proposals        # RateCue issue drafts written by the agent
 4. Check the model is fully on the GPU:  ollama ps   (should say 100% GPU)
EOF
