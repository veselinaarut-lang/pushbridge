#!/usr/bin/env python3
"""Initialize a customer's isolated local PushBridge identity and config."""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path.home() / ".config" / "pushbridge"
APP = Path.home() / ".local" / "share" / "pushbridge"
KEY = Path.home() / ".ssh" / "pushbridge_ed25519"
KNOWN = ROOT / "known_hosts"
CONFIG = ROOT / "config.json"
HOST_KEY = "proxy.tunnl.gg ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIN3HFkIcqgWI6Sa1E31KiUbcfcrX/5MZl4LnaQnUYL8K"
EXPECTED_FINGERPRINT = "SHA256:5uQ6VobmUpY4wyMmm5jnAwFtt3aX06WYDDM4ER+2WUw"


def run(args: list[str], *, input_text: str | None = None) -> str:
    result = subprocess.run(args, input=input_text, text=True, capture_output=True)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "command failed")[-1000:])
    return result.stdout.strip()


def initialize(repo: str, branch: str = "push-bridge") -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Repository must be owner/name.")
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", branch) or ".." in branch.split("/"):
        raise ValueError("Invalid branch name.")
    for binary in ("gh", "ssh", "ssh-keygen", "python"):
        if not shutil.which(binary):
            raise RuntimeError(f"Required command missing: {binary}")
    prefix = os.environ.get("PREFIX", "")
    if not prefix.startswith("/data/data/com.termux/files/usr"):
        raise RuntimeError("This installer must run inside Android Termux.")
    daemon_source = Path(__file__).with_name("bridge.py")
    agent_source = Path(__file__).with_name("agent_loop.py")
    rollback_source = Path(__file__).with_name("rollback-agent-loop.sh")
    maintenance_source = Path(__file__).with_name("maintenance.py")
    if not daemon_source.is_file():
        raise RuntimeError("Portable daemon file is missing beside setup.py.")
    if not agent_source.is_file() or not rollback_source.is_file() or not maintenance_source.is_file():
        raise RuntimeError("Agent Loop sidecar or rollback script is missing.")
    run(["gh", "auth", "status", "--hostname", "github.com"])
    metadata = json.loads(run(["gh", "api", f"repos/{repo}"]))
    if metadata.get("private") is not False or metadata.get("visibility") != "public":
        raise RuntimeError("Customer repository is not confirmed PUBLIC; setup stopped.")

    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(ROOT, 0o700)
    APP.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(APP, 0o700)
    KEY.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(KEY.parent, 0o700)

    if CONFIG.exists():
        existing = json.loads(CONFIG.read_text(encoding="utf-8"))
        if existing.get("repo") != repo:
            raise RuntimeError("A different PushBridge identity already exists here; refusing to overwrite it.")
        raise RuntimeError("This PushBridge identity is already initialized; refusing to overwrite its keys or state.")

    if KEY.exists() or Path(str(KEY) + ".pub").exists():
        raise RuntimeError("A key already exists at the PushBridge key path; refusing to reuse it.")

    try:
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(KEY)])
        os.chmod(KEY, 0o600)
        os.chmod(Path(str(KEY) + ".pub"), 0o644)

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as host_file:
            host_file.write(HOST_KEY + "\n")
            host_path = Path(host_file.name)
        try:
            fingerprint = run(["ssh-keygen", "-lf", str(host_path), "-E", "sha256"])
        finally:
            host_path.unlink(missing_ok=True)
        if EXPECTED_FINGERPRINT not in fingerprint:
            raise RuntimeError("Pinned tunnl.gg host key fingerprint mismatch.")

        KNOWN.write_text(HOST_KEY + "\n", encoding="utf-8")
        os.chmod(KNOWN, 0o600)
    except Exception:
        KEY.unlink(missing_ok=True)
        Path(str(KEY) + ".pub").unlink(missing_ok=True)
        KNOWN.unlink(missing_ok=True)
        raise
    config = {
        "version": 1,
        "repo": repo,
        "branch": branch,
        "device_id": secrets.token_hex(16),
        "ssh_key": str(KEY),
        "known_hosts": str(KNOWN),
        "tunnel_url": None,
    }
    temporary = Path(str(CONFIG) + ".tmp")
    temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(CONFIG)

    daemon_target = APP / "bridge.py"
    daemon_target.write_text(daemon_source.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(daemon_target, 0o700)

    # Install Agent Loop as an independent sidecar. The daemon, tunnel and
    # GitHub Actions workflow are deliberately not modified by this feature.
    agent_target = APP / "agent_loop.py"
    agent_target.write_text(agent_source.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(agent_target, 0o700)
    rollback_target = APP / "rollback-agent-loop.sh"
    rollback_target.write_text(rollback_source.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(rollback_target, 0o700)
    maintenance_target = APP / "maintenance.py"
    maintenance_target.write_text(maintenance_source.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(maintenance_target, 0o700)

    maintenance_launcher = Path(prefix) / "bin" / "pushbridge-maintenance"
    maintenance_launcher.write_text("""#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail
exec python "$HOME/.local/share/pushbridge/maintenance.py" "$@"
""", encoding="utf-8")
    os.chmod(maintenance_launcher, 0o700)

    agent_launcher = Path(prefix) / "bin" / "pushbridge-agent"
    agent_launcher.write_text("""#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail
exec python "$HOME/.local/share/pushbridge/agent_loop.py" "$@"
""", encoding="utf-8")
    os.chmod(agent_launcher, 0o700)

    rollback_launcher = Path(prefix) / "bin" / "rollback-agent-loop"
    rollback_launcher.write_text("""#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail
exec bash "$HOME/.local/share/pushbridge/rollback-agent-loop.sh"
""", encoding="utf-8")
    os.chmod(rollback_launcher, 0o700)

    launcher = Path(prefix) / "bin" / "pushbridge"
    launcher.write_text("""#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail
ROOT="$HOME/.config/pushbridge"
APP="$HOME/.local/share/pushbridge"
PID="$ROOT/daemon.pid"
LOG="$ROOT/bridge.log"
KEY="$HOME/.ssh/pushbridge_ed25519"
KNOWN="$ROOT/known_hosts"
mkdir -p "$ROOT"
case "${1:-status}" in
  register)
    exec ssh -tt -i "$KEY" -o IdentitiesOnly=yes -o UserKnownHostsFile="$KNOWN" -o StrictHostKeyChecking=yes link@proxy.tunnl.gg
    ;;
  start)
    if [[ -f "$PID" ]] && kill -0 "$(cat "$PID")" 2>/dev/null; then
      echo "PushBridge уже запущен (PID $(cat "$PID"))."; exit 0
    fi
    command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock || true
    nohup python "$APP/bridge.py" >> "$LOG" 2>&1 </dev/null &
    echo $! > "$PID"; chmod 600 "$PID"
    sleep 2
    if kill -0 "$(cat "$PID")" 2>/dev/null; then
      echo "PushBridge запущен (PID $(cat "$PID"))."
    else
      rm -f "$PID"; echo "Не удалось запустить. Последние строки лога:"; tail -n 40 "$LOG" 2>/dev/null || true; exit 1
    fi
    ;;
  stop)
    if [[ -f "$PID" ]]; then
      kill -TERM "$(cat "$PID")" 2>/dev/null || true
      rm -f "$PID"
    fi
    command -v termux-wake-unlock >/dev/null 2>&1 && termux-wake-unlock || true
    echo "Команда остановки отправлена."
    ;;
  status)
    if [[ -f "$PID" ]] && kill -0 "$(cat "$PID")" 2>/dev/null; then
      echo "PushBridge: RUNNING (PID $(cat "$PID"))"
    else
      echo "PushBridge: STOPPED"
    fi
    python - "$ROOT/config.json" <<'PY'
import json,sys
try:
 d=json.load(open(sys.argv[1],encoding="utf-8"))
 print("Repository:",d.get("repo","unknown"))
 print("Tunnel URL:",d.get("tunnel_url") or "ожидается запуск")
except Exception:
 print("Конфигурация не найдена.")
PY
    ;;
  logs) tail -n 100 "$LOG" 2>/dev/null || echo "Лог пока пуст." ;;
  *) echo "Использование: pushbridge {register|start|stop|status|logs}"; exit 2 ;;
esac
""", encoding="utf-8")
    os.chmod(launcher, 0o700)
    return config


def main() -> int:
    parser = argparse.ArgumentParser(description="Initialize a customer-owned PushBridge identity.")
    parser.add_argument("--repo", required=True, help="Customer's PUBLIC GitHub repository owner/name")
    parser.add_argument("--branch", default="push-bridge")
    args = parser.parse_args()
    try:
        config = initialize(args.repo, args.branch)
    except Exception as exc:
        parser.exit(1, f"ERROR: {exc}\n")
    print("Customer-local PushBridge identity initialized.")
    print("Repository:", config["repo"])
    print("Device ID:", config["device_id"])
    print("Private SSH key remains on this device:", config["ssh_key"])
    print("Next: register this new public key with tunnl.gg.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
