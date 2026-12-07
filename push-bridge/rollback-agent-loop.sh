#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail
ROOT="$HOME/.local/share/pushbridge-agent"
APP="$HOME/.local/share/pushbridge"
BIN="${PREFIX:-/data/data/com.termux/files/usr}/bin/pushbridge-agent"
ROLLBACK_BIN="${PREFIX:-/data/data/com.termux/files/usr}/bin/rollback-agent-loop"
echo "This removes only the Agent Loop sidecar and its local journal."
echo "The PushBridge daemon, config, SSH keys, GitHub repository and tunnel are not touched."
rm -f "$APP/agent_loop.py" "$APP/rollback-agent-loop.sh" "$BIN" "$ROLLBACK_BIN"
rm -rf "$ROOT"
echo "Agent Loop sidecar removed. Core PushBridge was left untouched."
