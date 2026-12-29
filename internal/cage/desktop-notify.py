#!/usr/bin/env python3
"""Bridge Claude Desktop Code-tab hooks into Cage's notification state.

Desktop starts the CLI without Cage's launch flags, so the terminal hook
injection in cli_channel.py never runs for it. At Desktop session start,
`install` merges the same hook set into the Desktop config directory's
settings.json (preserving the user's own settings and hooks). Each hook
then runs `hook <connection>`, which records turn completions and approval
requests in the same guest state directory the host watcher already reads
for terminals, under a `desktop-*` connection name.
"""
import copy
import fcntl
import json
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path

# Same state root cli_channel.py uses; keep the two definitions in step.
ROOT = (Path.home() / ".local/share/cage" if not os.path.lexists(Path.home() / ".local/share/workbench")
        and (Path.home() / ".local/share/cage").is_dir() else Path.home() / ".local/share/workbench") / "cli-channels"

EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
          "PostToolUseFailure", "Notification", "Stop", "StopFailure", "SessionEnd")
MARKER = "desktop-notify.py"


def valid_connection(connection):
    return bool(re.fullmatch(r"desktop-[A-Za-z0-9_-]{1,64}", connection or ""))


def hook_command(connection):
    return f"/usr/bin/python3 -I /usr/local/lib/{MARKER} hook {connection}"


def is_ours(handler):
    return isinstance(handler, dict) and MARKER in str(handler.get("command", ""))


def merge_settings(settings, connection):
    """Return settings with Cage's Desktop hooks merged in, idempotently."""
    if not isinstance(settings, dict):
        raise ValueError("settings.json is not an object")
    hooks = settings.get("hooks")
    if hooks is None:
        hooks = {}
    if not isinstance(hooks, dict):
        raise ValueError("settings.json hooks is not an object")
    handler = {"type": "command", "command": hook_command(connection), "timeout": 5}
    for event in EVENTS:
        groups = hooks.get(event)
        if groups is None:
            groups = []
        if not isinstance(groups, list):
            raise ValueError(f"settings.json hooks.{event} is not a list")
        kept = []
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                group = {**group, "hooks": [h for h in group["hooks"] if not is_ours(h)]}
                if not group["hooks"]:
                    continue
            kept.append(group)
        kept.append({"hooks": [dict(handler)]})
        hooks[event] = kept
    settings["hooks"] = hooks
    return settings


def atomic_write_json(path, value):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(name, 0o600)
        os.replace(name, path)
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def install(config_dir, connection):
    if not valid_connection(connection):
        raise ValueError("invalid connection")
    config = Path(config_dir)
    if os.path.islink(config):
        raise ValueError("refusing a linked config directory")
    config.mkdir(parents=True, exist_ok=True)
    path = config / "settings.json"
    if os.path.islink(path):
        raise ValueError("refusing a linked settings.json")
    settings = {}
    if path.exists():
        settings = json.loads(path.read_text(encoding="utf-8"))
    merged = merge_settings(copy.deepcopy(settings), connection)
    if merged != settings:
        atomic_write_json(path, merged)


def update_state(connection, mutate):
    folder = ROOT / connection
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = folder / "state.lock"
    with open(lock_path, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = folder / "state.json"
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                state = {}
        except (OSError, ValueError):
            state = {}
        mutate(state)
        atomic_write_json(path, state)


def hook(connection, payload):
    if not valid_connection(connection):
        return
    event = payload.get("hook_event_name")

    def mutate(state):
        state["updated_at"] = time.time()
        if payload.get("session_id"):
            state["cli_id"] = str(payload["session_id"])
        if payload.get("cwd"):
            state["workspace"] = str(payload["cwd"])
        state["closed"] = False
        if event in ("UserPromptSubmit", "PreToolUse"):
            state["busy"] = True
        if event in ("UserPromptSubmit", "PreToolUse", "PostToolUse",
                     "PostToolUseFailure", "Stop", "StopFailure"):
            state["approvals"] = []
        if event == "Notification" and payload.get("notification_type") == "permission_prompt":
            approvals = state.get("approvals")
            if not isinstance(approvals, list):
                approvals = []
            approvals.append({"id": str(uuid.uuid4())})
            state["approvals"] = approvals
        if event == "Stop" and state.get("busy"):
            state["turn_done"] = int(state.get("turn_done") or 0) + 1
        if event in ("Stop", "StopFailure", "SessionEnd"):
            state["busy"] = False

    update_state(connection, mutate)


def main(argv):
    if len(argv) >= 4 and argv[1] == "install":
        install(argv[2], argv[3])
        return 0
    if len(argv) >= 3 and argv[1] == "hook":
        try:
            payload = json.load(sys.stdin)
        except ValueError:
            payload = {}
        if isinstance(payload, dict):
            hook(argv[2], payload)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
