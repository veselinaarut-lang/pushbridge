#!/usr/bin/env python3
"""Check, repair and safely remove only the customer-local PushBridge install."""
from __future__ import annotations

import argparse
import ast
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

PREFIX = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
HOME = Path.home()
CONFIG_DIR = HOME / ".config/pushbridge"
CONFIG = CONFIG_DIR / "config.json"
APP = HOME / ".local/share/pushbridge"
KEY = HOME / ".ssh/pushbridge_ed25519"
BIN = PREFIX / "bin"
MANAGED = ("pushbridge", "pushbridge-agent", "rollback-agent-loop", "pushbridge-maintenance")


def load_config():
    if not CONFIG.is_file():
        raise RuntimeError("PushBridge config is missing; refusing to guess its identity.")
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"PushBridge config is unreadable; no files were changed: {exc}") from exc
    if not isinstance(cfg, dict) or not isinstance(cfg.get("repo"), str) or cfg["repo"].count("/") != 1:
        raise RuntimeError("PushBridge config is invalid; no files were changed.")
    return cfg


def check():
    problems = []
    try:
        cfg = load_config()
    except Exception as exc:
        print("CONFIG: FAIL -", exc)
        return 2
    print("CONFIG: OK -", cfg["repo"])
    paths = (
        ("SSH private key", KEY),
        ("SSH public key", Path(str(KEY) + ".pub")),
        ("known_hosts", CONFIG_DIR / "known_hosts"),
        ("daemon", APP / "bridge.py"),
        ("Agent Loop", APP / "agent_loop.py"),
        ("Agent Loop rollback", APP / "rollback-agent-loop.sh"),
        ("maintenance", APP / "maintenance.py"),
    )
    for label, path in paths:
        ok = path.is_file()
        print(f"{label}: {'OK' if ok else 'MISSING'}")
        if not ok:
            problems.append(label)
    for name in MANAGED:
        ok = (BIN / name).is_file()
        print(f"launcher {name}: {'OK' if ok else 'MISSING'}")
        if not ok:
            problems.append("launcher " + name)
    if shutil.which("gh"):
        result = subprocess.run(
            ["gh", "api", f"repos/{cfg['repo']}", "--jq", ".visibility"],
            capture_output=True, text=True,
        )
        public = result.returncode == 0 and result.stdout.strip() == "public"
        print("GitHub repository:", "PUBLIC" if public else "UNAVAILABLE/NOT PUBLIC")
        if not public:
            problems.append("GitHub public repository verification")
    else:
        print("GitHub CLI: MISSING")
        problems.append("gh")
    print("CHECK:", "FAILED" if problems else "PASSED")
    return 1 if problems else 0


def _launcher_templates(source: Path):
    setup_file = source / "setup.py"
    if not setup_file.is_file():
        raise RuntimeError("Repair source is missing setup.py.")
    tree = ast.parse(setup_file.read_text(encoding="utf-8"))
    core = None
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "write_text" and node.args
                and isinstance(node.args[0], ast.Constant)):
            value = node.args[0].value
            if isinstance(value, str) and value.startswith("#!/data/data/com.termux") and "case" in value and "pushbridge" in value:
                core = value
                break
    if core is None:
        raise RuntimeError("Could not safely extract the reviewed PushBridge launcher template.")
    return {
        "pushbridge": core,
        "pushbridge-agent": '#!/data/data/com.termux/files/usr/bin/bash\nset -Eeuo pipefail\nexec python "$HOME/.local/share/pushbridge/agent_loop.py" "$@"\n',
        "rollback-agent-loop": '#!/data/data/com.termux/files/usr/bin/bash\nset -Eeuo pipefail\nexec bash "$HOME/.local/share/pushbridge/rollback-agent-loop.sh"\n',
        "pushbridge-maintenance": '#!/data/data/com.termux/files/usr/bin/bash\nset -Eeuo pipefail\nexec python "$HOME/.local/share/pushbridge/maintenance.py" "$@"\n',
    }


def repair(source):
    load_config()
    if not KEY.is_file() or not Path(str(KEY) + ".pub").is_file() or not (CONFIG_DIR / "known_hosts").is_file():
        raise RuntimeError("Identity files are missing. Repair will not generate or replace SSH keys.")
    source = Path(source)
    names = ("bridge.py", "agent_loop.py", "rollback-agent-loop.sh", "maintenance.py")
    for name in names:
        if not (source / name).is_file():
            raise RuntimeError(f"Repair source is incomplete: {name}")
    templates = _launcher_templates(source)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = HOME / ".local/share/pushbridge-repair-backups" / stamp
    backup.mkdir(mode=0o700, parents=True, exist_ok=False)
    touched = []
    try:
        for name in names:
            target = APP / name
            if target.exists():
                shutil.copy2(target, backup / name)
            touched.append(target)
            temp = target.with_name(target.name + ".repair-tmp")
            shutil.copyfile(source / name, temp)
            os.chmod(temp, 0o700)
            os.replace(temp, target)
        BIN.mkdir(parents=True, exist_ok=True)
        for name, content in templates.items():
            target = BIN / name
            if target.exists():
                shutil.copy2(target, backup / (name + ".launcher"))
            touched.append(target)
            temp = target.with_name(target.name + ".repair-tmp")
            temp.write_text(content, encoding="utf-8")
            os.chmod(temp, 0o700)
            os.replace(temp, target)
    except Exception:
        for target in reversed(touched):
            saved = backup / (target.name + (".launcher" if target.parent == BIN else ""))
            if saved.exists():
                shutil.copy2(saved, target)
            elif target.exists():
                target.unlink()
        raise
    print("Repair completed. Existing config, SSH keys, repository and tunnel identity were preserved.")
    print("Pre-repair copies:", backup)
    return check()


def uninstall():
    cfg = load_config()
    print("This stops PushBridge and moves only its local config, runtime, SSH key and launchers into a private backup.")
    print("The GitHub repository and tunnl.gg account will NOT be deleted.")
    if input("Type REMOVE PUSHBRIDGE to continue: ").strip() != "REMOVE PUSHBRIDGE":
        print("Cancelled; nothing changed.")
        return 0
    pidfile = CONFIG_DIR / "daemon.pid"
    if pidfile.is_file():
        try:
            raw = pidfile.read_text().strip()
            if raw.isdigit():
                pid = int(raw)
                proc = Path(f"/proc/{pid}/cmdline")
                cmdline = proc.read_bytes().replace(bytes([0]), b" ").decode(errors="replace") if proc.exists() else ""
                if str(APP / "bridge.py") in cmdline:
                    subprocess.run(["kill", "-TERM", str(pid)], check=False)
        except Exception as exc:
            print("Warning: daemon stop check:", exc)
    if shutil.which("termux-wake-unlock"):
        subprocess.run(["termux-wake-unlock"], check=False)
    backup = HOME / ".local/share/pushbridge-uninstall-backups" / datetime.now().strftime("%Y%m%d-%H%M%S")
    backup.mkdir(mode=0o700, parents=True, exist_ok=False)
    targets = [CONFIG_DIR, APP, KEY, Path(str(KEY) + ".pub"), *[BIN / name for name in MANAGED]]
    for path in targets:
        if path.exists() or path.is_symlink():
            destination = backup / path.name
            if destination.exists():
                destination = backup / (path.name + "-" + str(len(list(backup.iterdir()))))
            shutil.move(str(path), str(destination))
    os.chmod(backup, 0o700)
    print("Local PushBridge removed. Private recovery backup:", backup)
    print("GitHub repository retained:", cfg["repo"])
    return 0


def main():
    parser = argparse.ArgumentParser(description="PushBridge maintenance")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("check")
    fix = sub.add_parser("repair")
    fix.add_argument("--source", required=True)
    sub.add_parser("uninstall")
    args = parser.parse_args()
    try:
        if args.action == "check":
            return check()
        if args.action == "repair":
            return repair(args.source)
        return uninstall()
    except Exception as exc:
        print("ERROR:", exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
