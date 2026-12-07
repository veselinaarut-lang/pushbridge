#!/usr/bin/env python3
"""Rollbackable, local Agent Loop journal for PushBridge.

Work cycle: command → result → analysis → next command.

This module records checkpoints and next actions. It does not execute shell
commands or wake ChatGPT; a resumed ChatGPT session reads the journal and
chooses the next safe action.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path.home() / ".local" / "share" / "pushbridge-agent"
STATE = ROOT / "state.json"
STATUSES = {"RUNNING", "WAITING_CHATGPT", "WAITING_APPROVAL", "COMPLETED", "NEED_RECOVERY"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load() -> dict:
    if not STATE.exists():
        raise RuntimeError("Agent Loop is not initialized. Run: pushbridge-agent init --goal '...'")
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Agent Loop state is unreadable; refusing to overwrite it: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != 1 or data.get("status") not in STATUSES:
        raise RuntimeError("Agent Loop state is invalid; refusing to overwrite it.")
    return data


def save(data: dict) -> None:
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(ROOT, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=".state-", dir=str(ROOT))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, STATE)
        os.chmod(STATE, 0o600)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def cmd_init(args) -> None:
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if STATE.exists():
        raise RuntimeError("State already exists; refusing to overwrite it. Use update.")
    data = {
        "schema": 1, "goal": args.goal, "status": "RUNNING",
        "created_at": now(), "updated_at": now(), "current_step": 1,
        "last_result": None, "analysis": None, "next_action": None,
        "checkpoints": [{"step": 1, "at": now(), "event": "initialized"}],
        "history": []
    }
    save(data)
    print(f"Agent Loop initialized: {STATE}")
    print("Status: RUNNING")


def cmd_update(args) -> None:
    data = load()
    if args.status:
        data["status"] = args.status
    if args.result is not None:
        data["last_result"] = args.result
    if args.analysis is not None:
        data["analysis"] = args.analysis
    if args.next_action is not None:
        data["next_action"] = args.next_action
    if args.advance:
        data["current_step"] = int(data.get("current_step", 0)) + 1
    entry = {
        "at": now(), "status": data["status"],
        "result": args.result, "analysis": args.analysis,
        "next_action": args.next_action, "advance": bool(args.advance)
    }
    data.setdefault("history", []).append(entry)
    data.setdefault("checkpoints", []).append({
        "step": data.get("current_step", 1), "at": entry["at"],
        "event": "update", "status": data["status"]
    })
    data["updated_at"] = entry["at"]
    save(data)
    print(f"Updated: {data['status']} (step {data.get('current_step', 1)})")


def cmd_show(_args) -> None:
    data = load()
    print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser():
    parser = argparse.ArgumentParser(description="PushBridge Agent Loop journal")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="start a new resumable goal")
    init.add_argument("--goal", required=True)
    init.set_defaults(func=cmd_init)
    update = sub.add_parser("update", help="record result, analysis and next action")
    update.add_argument("--status", choices=sorted(STATUSES))
    update.add_argument("--result")
    update.add_argument("--analysis")
    update.add_argument("--next-action")
    update.add_argument("--advance", action="store_true")
    update.set_defaults(func=cmd_update)
    show = sub.add_parser("show", help="show current loop state")
    show.set_defaults(func=cmd_show)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except Exception as exc:
        parser.exit(1, f"ERROR: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
