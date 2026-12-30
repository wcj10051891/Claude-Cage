#!/usr/bin/env python3
"""Bridge Claude Desktop Code-tab hooks into Cage's notification state.

Desktop starts the CLI without Cage's launch flags, so the terminal hook
injection in cli_channel.py never runs for it. At Desktop session start,
`install` merges the hook set into the Desktop config directory's
settings.json (preserving the user's own settings and hooks) and records a
lease naming the session process. At Desktop stop, `uninstall` removes
exactly the handlers `install` added; if another Desktop instance sharing
the config directory is still running, the handlers are repointed at that
instance instead. Hooks that outlive their Desktop (abnormal exit, or an
install from before leases existed) remove themselves on the next event
instead of recording it.

The hook command carries only the Desktop instance ("scope"). Each hook
event derives a per-Code-session connection, desktop-<hash of config_dir and
session_id>, so parallel sessions keep separate state directories: one
session's progress never clears another session's pending approval, and
repointing hooks at a surviving Desktop sharing the config directory keeps
an active session's state intact. Events record turn completions and approval
requests in the same guest state directory the host watcher already reads
for terminals.
"""
import contextlib
import copy
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path


def real_home():
    """Return the account's real home directory even when HOME is overridden
    (for example, linux-account-desktop.sh sets HOME=$base/home)."""
    try:
        import pwd
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        if pw_dir:
            return Path(pw_dir)
    except (ImportError, KeyError, OSError):
        pass
    return Path.home()


def default_config_dir():
    return real_home() / ".claude"


# Same state root cli_channel.py uses; keep the two definitions in step,
# resolved from real_home() so HOME overrides cannot split leases or state.
_HOME = real_home()
ROOT = (_HOME / ".local/share/cage" if not os.path.lexists(_HOME / ".local/share/workbench")
        and (_HOME / ".local/share/cage").is_dir() else _HOME / ".local/share/workbench") / "cli-channels"

EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
          "PostToolUseFailure", "Notification", "Stop", "StopFailure", "SessionEnd")
MARKER = "desktop-notify.py"
# Only a handler whose command is exactly the one install writes is ours.
# A user hook that merely mentions the file, or one the user edited, is
# theirs and is never removed.
HOOK_COMMAND = re.compile(
    r"^/usr/bin/python3 -I /usr/local/lib/desktop-notify\.py hook (desktop-[A-Za-z0-9_-]{1,64})$")
SESSION_CONNECTION = re.compile(r"^desktop-[0-9a-f]{24}$")
LEASE_DIR = ".desktop-leases"
# Per-session state directories are pruned at Desktop start once they are
# closed and an hour old, or untouched for a week either way.
CLOSED_PRUNE_AGE = 3600
STALE_PRUNE_AGE = 7 * 24 * 3600


def valid_connection(connection):
    return bool(re.fullmatch(r"desktop-[A-Za-z0-9_-]{1,64}", connection or ""))


def hook_command(scope):
    return f"/usr/bin/python3 -I /usr/local/lib/{MARKER} hook {scope}"


def is_ours(handler):
    return (isinstance(handler, dict) and handler.get("type") == "command"
            and bool(HOOK_COMMAND.fullmatch(str(handler.get("command", "")))))


def strip_settings(settings):
    """Return (settings, removed) with Cage's Desktop handlers taken out.

    User settings, user hooks and groups that still hold user hooks are
    preserved, including a group whose matcher the user set. Groups and
    event lists emptied by the removal are dropped; anything malformed is
    left exactly as found rather than rewritten.
    """
    removed = 0
    if not isinstance(settings, dict):
        return settings, removed
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return settings, removed
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept = []
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                handlers = [h for h in group["hooks"] if not is_ours(h)]
                if len(handlers) != len(group["hooks"]):
                    removed += len(group["hooks"]) - len(handlers)
                    if not handlers:
                        continue
                    group = {**group, "hooks": handlers}
            kept.append(group)
        if kept:
            hooks[event] = kept
        elif groups:
            # The list held only our groups; an originally empty list is
            # the user's and stays.
            del hooks[event]
    if removed and not hooks:
        del settings["hooks"]
    return settings, removed


def merge_settings(settings, scope):
    """Return settings with Cage's Desktop hooks merged in, idempotently."""
    if not isinstance(settings, dict):
        raise ValueError("settings.json is not an object")
    hooks = settings.get("hooks")
    if hooks is not None and not isinstance(hooks, dict):
        raise ValueError("settings.json hooks is not an object")
    # Drop handlers from an earlier install (any scope, any event) first,
    # so exactly one handler per event remains and it names this scope.
    settings, _ = strip_settings(settings)
    hooks = settings.get("hooks")
    if hooks is None:
        hooks = {}
    handler = {"type": "command", "command": hook_command(scope), "timeout": 5}
    for event in EVENTS:
        groups = hooks.get(event)
        if groups is None:
            groups = []
        if not isinstance(groups, list):
            raise ValueError(f"settings.json hooks.{event} is not a list")
        hooks[event] = [*groups, {"hooks": [dict(handler)]}]
    settings["hooks"] = hooks
    return settings


def atomic_write_json(path, value, mode=0o600):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(name, mode)
        os.replace(name, path)
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def settings_path(config_dir):
    config = Path(config_dir)
    if os.path.islink(config):
        raise ValueError("refusing a linked config directory")
    path = config / "settings.json"
    if os.path.islink(path):
        raise ValueError("refusing a linked settings.json")
    return config, path


def update_settings(path, transform):
    """Apply transform to settings.json, retrying if the file changed
    under us (the user or Desktop editing it concurrently) so their edit
    is merged with ours instead of overwritten."""
    for _ in range(3):
        raw = path.read_bytes() if path.exists() else None
        settings = json.loads(raw.decode("utf-8")) if raw is not None else {}
        if not isinstance(settings, dict):
            raise ValueError("settings.json is not an object")
        updated = transform(copy.deepcopy(settings))
        if updated == settings:
            return
        current = path.read_bytes() if path.exists() else None
        if current != raw:
            continue
        # Keep the permissions the user's file already had.
        mode = path.stat().st_mode & 0o777 if raw is not None else 0o600
        atomic_write_json(path, updated, mode)
        return
    raise ValueError("settings.json kept changing")


@contextlib.contextmanager
def settings_lock():
    """Serialize install/uninstall so concurrent Desktops cannot interleave
    a settings.json read-modify-write or a lease check with a removal."""
    folder = ROOT / LEASE_DIR
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(folder / ".lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def proc_stat(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None, None
    # Field 3 is state, field 22 overall is start_time; comm in parentheses
    # may contain spaces and parens.
    fields = stat.rpartition(")")[2].split()
    state = fields[0] if fields else None
    start_time = fields[19] if len(fields) > 19 else None
    return state, start_time


def proc_start_time(pid):
    return proc_stat(pid)[1]


def proc_cgroup(pid):
    try:
        content = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in content.splitlines():
        if line.startswith("0::"):
            return line.strip()
    stripped = content.strip()
    return stripped or None


def pid_alive(pid, start_time=None):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    state, current = proc_stat(pid)
    if state == "Z":
        return False
    if start_time is not None:
        # A reused pid has a different start time. If /proc is unreadable,
        # existence alone decides rather than declaring a live Desktop dead.
        if current is not None and str(current) != str(start_time):
            return False
    return True


def lease_path(scope):
    return ROOT / LEASE_DIR / f"{scope}.json"


def read_lease(scope):
    try:
        lease = json.loads(lease_path(scope).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return lease if isinstance(lease, dict) else None


def lease_live(lease):
    return bool(lease) and pid_alive(lease.get("pid"), lease.get("start_time"))


def write_lease(scope, config, pid):
    folder = ROOT / LEASE_DIR
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write_json(lease_path(scope), {
        "scope": scope,
        "config": str(config),
        "pid": pid,
        "start_time": proc_start_time(pid),
        "cgroup": proc_cgroup(pid),
        "installed_at": time.time(),
    })


def live_leases(config, exclude_scope, *, prune=True):
    """Live leases for the same config directory, pruning dead ones for
    that config only (never another config directory's dead lease)."""
    folder = ROOT / LEASE_DIR
    live = []
    try:
        entries = list(folder.glob("desktop-*.json"))
    except OSError:
        return live
    target = os.path.realpath(str(config))
    for entry in entries:
        scope = entry.name[:-len(".json")]
        if scope == exclude_scope or not valid_connection(scope):
            continue
        lease = read_lease(scope)
        if lease is None:
            # Unreadable/corrupt lease file with no config path.
            if prune:
                with contextlib.suppress(OSError):
                    entry.unlink()
            continue
        lease_config = lease.get("config")
        if lease_config and os.path.realpath(str(lease_config)) != target:
            continue
        if not lease_live(lease):
            # Only prune dead leases belonging to this config (or missing config).
            if prune:
                with contextlib.suppress(OSError):
                    entry.unlink()
            continue
        if lease_config:
            live.append(lease)
    live.sort(key=lambda lease: lease.get("installed_at") or 0)
    return live


def prune_state_dirs(now=None):
    """Best-effort removal of finished per-session state directories."""
    now = time.time() if now is None else now
    try:
        entries = list(ROOT.iterdir())
    except OSError:
        return
    for entry in entries:
        if not SESSION_CONNECTION.fullmatch(entry.name) and entry.name != "desktop-default":
            continue
        try:
            state = json.loads((entry / "state.json").read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                state = {}
            updated = state.get("updated_at")
            if not isinstance(updated, (int, float)):
                updated = (entry / "state.json").stat().st_mtime
        except (OSError, ValueError):
            continue
        age = now - updated
        if age > STALE_PRUNE_AGE or (state.get("closed") and age > CLOSED_PRUNE_AGE):
            # Acquire state.lock non-blockingly and re-check right before
            # deleting so an active or resuming session is never wiped.
            try:
                lock = open(entry / "state.lock", "a+")
            except OSError:
                continue
            with lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    continue
                try:
                    fresh = json.loads((entry / "state.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(fresh, dict) and fresh.get("updated_at") != updated:
                    continue
                shutil.rmtree(entry, ignore_errors=True)


def install(config_dir, scope, pid=None):
    if not valid_connection(scope):
        raise ValueError("invalid connection")
    config, path = settings_path(config_dir)
    config.mkdir(parents=True, exist_ok=True)
    with settings_lock():
        # The lease lands before the hooks, so a hook event can never see
        # handlers whose Desktop has no lease and mistake them for orphans.
        # If updating settings.json fails, restore the previous lease (or
        # drop the new one) so no bogus lease is left behind.
        previous_lease = read_lease(scope)
        write_lease(scope, config, pid or os.getppid())
        try:
            update_settings(path, lambda settings: merge_settings(settings, scope))
        except BaseException:
            if previous_lease is not None:
                with contextlib.suppress(OSError):
                    atomic_write_json(lease_path(scope), previous_lease)
            else:
                with contextlib.suppress(OSError):
                    lease_path(scope).unlink()
            raise
        prune_state_dirs()


def uninstall(scope, config_dir=None, *, only_if_dead=False):
    """Remove this scope's lease and, unless another live Desktop shares
    the config directory, the handlers install added.

    When only_if_dead is True (orphan hook self-uninstall), a scope whose
    lease has become live again (e.g. Desktop restarted concurrently) is
    left untouched. Returns the scope the handlers now name when they stay
    for a surviving instance, else None. A settings.json the user broke or
    linked is left untouched (the error propagates, keeping the lease so
    cleanup can retry later); only exact install-written commands are ever
    removed, so user edits survive.
    """
    if not valid_connection(scope):
        raise ValueError("invalid connection")
    with settings_lock():
        lease = read_lease(scope)
        if only_if_dead and lease_live(lease):
            return scope
        # The lease holds the real config path; a caller's CLAUDE_CONFIG_DIR
        # may be a runtime alias for it. The argument only fills in when
        # no lease exists (hooks from before leases).
        config = (lease or {}).get("config") or config_dir
        if not config:
            return None
        config, path = settings_path(config)
        survivors = live_leases(config, scope)
        if path.exists():
            if survivors:
                # Repoint the handlers at the surviving instance; leaving them
                # naming the stopped scope would make its hooks look orphaned.
                update_settings(path, lambda settings: merge_settings(settings, survivors[0]["scope"]))
            else:
                update_settings(path, lambda settings: strip_settings(settings)[0])
        with contextlib.suppress(OSError):
            lease_path(scope).unlink()
        return survivors[0]["scope"] if survivors else None


def session_connection(config_dir, payload):
    """Per-Code-session connection name, or None if the event cannot be
    attributed to one session. Unattributable events are dropped rather
    than recorded in a shared directory other sessions could clear. Keyed
    by config_dir rather than scope so repointing hooks across Desktops
    sharing a config directory preserves active session state."""
    session_id = payload.get("session_id")
    if isinstance(session_id, str) and session_id:
        identity = "session:" + session_id
    elif isinstance(payload.get("transcript_path"), str) and payload["transcript_path"]:
        identity = "transcript:" + payload["transcript_path"]
    else:
        return None
    digest = hashlib.sha256(f"{os.path.realpath(str(config_dir))}\0{identity}".encode()).hexdigest()
    return f"desktop-{digest[:24]}"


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


def hook(scope, payload):
    if not valid_connection(scope):
        return
    lease = read_lease(scope)
    if not lease_live(lease):
        # The Desktop that installed these hooks is gone (abnormal exit,
        # or an install predating leases). Remove the handlers instead of
        # recording, unless a surviving instance sharing the config takes
        # them over (or this scope restarted concurrently), in which case
        # this event belongs to that live instance.
        fallback_config = os.environ.get("CLAUDE_CONFIG_DIR") or str(default_config_dir())
        try:
            scope = uninstall(scope, fallback_config, only_if_dead=True)
        except Exception:
            scope = None
        if not scope:
            return
        lease = read_lease(scope)
        if not lease_live(lease):
            return
    lease_config = lease.get("config")
    if not lease_config:
        return
    # Terminal Claude Code sharing the same settings.json runs in a
    # different systemd cgroup than any live Desktop sharing this config;
    # drop its events so it does not double-notify as Desktop.
    my_cgroup = proc_cgroup(os.getpid())
    if my_cgroup:
        candidates = [lease, *live_leases(lease_config, scope, prune=False)]
        allowed_cgroups = {
            c.get("cgroup") for c in candidates
            if isinstance(c.get("cgroup"), str) and c.get("cgroup")
        }
        if allowed_cgroups and my_cgroup not in allowed_cgroups:
            return
    connection = session_connection(lease_config, payload)
    if connection is None:
        return
    event = payload.get("hook_event_name")

    def mutate(state):
        state["updated_at"] = time.time()
        if payload.get("session_id"):
            state["cli_id"] = str(payload["session_id"])
        if payload.get("cwd"):
            state["workspace"] = str(payload["cwd"])
        if event == "SessionStart" and payload.get("source") != "compact":
            # A (re)started session inherits nothing from the state a
            # previous run of the same session left behind: a stale
            # approval or turn count would otherwise look fresh to the
            # watcher. Compaction is mid-turn and keeps everything.
            state["epoch"] = uuid.uuid4().hex
            state["turn_done"] = 0
            state["approvals"] = []
            state["busy"] = False
        if not state.get("epoch"):
            state["epoch"] = uuid.uuid4().hex
        state["closed"] = event == "SessionEnd"
        if event in ("UserPromptSubmit", "PreToolUse"):
            state["busy"] = True
        if event in ("UserPromptSubmit", "PreToolUse", "PostToolUse",
                     "PostToolUseFailure", "Stop", "StopFailure", "SessionEnd"):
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
        pid = int(argv[4]) if len(argv) >= 5 and argv[4].isdigit() else None
        install(argv[2], argv[3], pid)
        return 0
    if len(argv) >= 3 and argv[1] == "uninstall":
        uninstall(argv[2], argv[3] if len(argv) >= 4 else None)
        return 0
    if len(argv) >= 3 and argv[1] == "hook":
        try:
            payload = json.load(sys.stdin)
        except ValueError:
            payload = {}
        if isinstance(payload, dict):
            # A notification hook must never fail the Code session.
            with contextlib.suppress(Exception):
                hook(argv[2], payload)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
