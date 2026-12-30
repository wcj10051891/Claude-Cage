import contextlib
import importlib.util
import json
import os
import pathlib
import select
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location(
    "desktop_notify", pathlib.Path(__file__).with_name("desktop-notify.py"))
notify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notify)

SCOPE = "desktop-default"


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", ""])
    proc.wait()
    return proc.pid


class DesktopNotifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name) / "state"
        self.config = pathlib.Path(self.tmp.name) / "config"
        self.config.mkdir()
        self.saved_root = notify.ROOT
        notify.ROOT = self.root
        self.addCleanup(setattr, notify, "ROOT", self.saved_root)

    def settings(self):
        return json.loads((self.config / "settings.json").read_text())

    def write_settings(self, value):
        (self.config / "settings.json").write_text(json.dumps(value))

    def our_commands(self, settings=None):
        settings = self.settings() if settings is None else settings
        commands = []
        for groups in (settings.get("hooks") or {}).values():
            for group in groups:
                if isinstance(group, dict):
                    for handler in group.get("hooks") or []:
                        if notify.is_ours(handler):
                            commands.append(handler["command"])
        return commands

    def state(self, config, session_id):
        connection = notify.session_connection(config, {"session_id": session_id})
        return json.loads((self.root / connection / "state.json").read_text())

    def hook(self, scope, event, session_id, **extra):
        notify.hook(scope, {"hook_event_name": event, "session_id": session_id, **extra})

    def test_install_merges_and_is_idempotent(self):
        self.write_settings({
            "model": "opus",
            "hooks": {"Stop": [{"hooks": [
                {"type": "command", "command": "mine"},
                # A user hook that merely mentions the helper is not ours.
                {"type": "command", "command": "echo desktop-notify.py"},
            ]}]},
        })
        notify.install(str(self.config), SCOPE, os.getpid())
        first = self.settings()
        notify.install(str(self.config), SCOPE, os.getpid())
        second = self.settings()
        self.assertEqual(first, second)
        self.assertEqual(second["model"], "opus")
        stop = [h["command"] for g in second["hooks"]["Stop"] for h in g["hooks"]]
        self.assertIn("mine", stop)
        self.assertIn("echo desktop-notify.py", stop)
        self.assertEqual(len(self.our_commands(second)), len(notify.EVENTS))
        for event in notify.EVENTS:
            self.assertIn(event, second["hooks"])

    def test_install_refuses_invalid_settings(self):
        (self.config / "settings.json").write_text("[]")
        with self.assertRaises(ValueError):
            notify.install(str(self.config), SCOPE, os.getpid())

    def test_uninstall_removes_only_our_handlers(self):
        self.write_settings({
            "model": "opus",
            "hooks": {"Stop": [{"matcher": "Bash", "hooks": [
                {"type": "command", "command": "mine"},
            ]}]},
        })
        notify.install(str(self.config), SCOPE, os.getpid())
        # The user edits settings while Desktop runs: a new hook, a model
        # change, and our handler copied to another event.
        settings = self.settings()
        settings["model"] = "sonnet"
        settings["hooks"]["PreCompact"] = [{"hooks": [
            {"type": "command", "command": notify.hook_command(SCOPE), "timeout": 5},
            {"type": "command", "command": "also-mine"},
        ]}]
        # A handler the user edited is theirs and must survive.
        settings["hooks"]["SessionEnd"].append({"hooks": [
            {"type": "command", "command": notify.hook_command(SCOPE) + " --mine"},
        ]})
        self.write_settings(settings)

        self.assertIsNone(notify.uninstall(SCOPE, str(self.config)))
        after = self.settings()
        self.assertEqual(after["model"], "sonnet")
        self.assertEqual(self.our_commands(after), [])
        self.assertEqual(after["hooks"]["Stop"],
                         [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}])
        self.assertEqual(after["hooks"]["PreCompact"],
                         [{"hooks": [{"type": "command", "command": "also-mine"}]}])
        self.assertEqual(after["hooks"]["SessionEnd"],
                         [{"hooks": [{"type": "command",
                                      "command": notify.hook_command(SCOPE) + " --mine"}]}])
        # Events that held only our handler are gone entirely.
        self.assertNotIn("UserPromptSubmit", after["hooks"])
        # Uninstalling again changes nothing.
        before = (self.config / "settings.json").read_text()
        self.assertIsNone(notify.uninstall(SCOPE, str(self.config)))
        self.assertEqual((self.config / "settings.json").read_text(), before)

    def test_uninstall_without_user_hooks_removes_hooks_key(self):
        notify.install(str(self.config), SCOPE, os.getpid())
        self.assertIsNone(notify.uninstall(SCOPE, str(self.config)))
        self.assertEqual(self.settings(), {})

    def test_uninstall_refuses_malformed_settings(self):
        notify.install(str(self.config), SCOPE, os.getpid())
        (self.config / "settings.json").write_text("{broken")
        with self.assertRaises(ValueError):
            notify.uninstall(SCOPE, str(self.config))
        self.assertEqual((self.config / "settings.json").read_text(), "{broken")
        self.assertTrue(notify.lease_path(SCOPE).exists())

    def test_uninstall_repoints_handlers_at_surviving_instance(self):
        other = "desktop-0123456789abcdef01234567"
        notify.install(str(self.config), SCOPE, os.getpid())
        notify.install(str(self.config), other, os.getpid())
        # Handlers name the last installer; stopping it must repoint them
        # at the survivor, not remove them or leave them orphaned.
        self.assertEqual(notify.uninstall(other, str(self.config)), SCOPE)
        self.assertEqual(set(self.our_commands()), {notify.hook_command(SCOPE)})
        self.hook(SCOPE, "UserPromptSubmit", "s1", cwd="/tmp/proj")
        self.assertTrue(self.state(self.config, "s1")["busy"])
        self.assertIsNone(notify.uninstall(SCOPE, str(self.config)))
        self.assertEqual(self.our_commands(), [])

    def test_uninstall_ignores_dead_survivor(self):
        other = "desktop-0123456789abcdef01234567"
        notify.install(str(self.config), other, dead_pid())
        notify.install(str(self.config), SCOPE, os.getpid())
        self.assertIsNone(notify.uninstall(SCOPE, str(self.config)))
        self.assertEqual(self.our_commands(), [])
        self.assertFalse(notify.lease_path(other).exists())

    def test_hook_records_turn_and_approval(self):
        notify.install(str(self.config), SCOPE, os.getpid())
        self.hook(SCOPE, "UserPromptSubmit", "s1", cwd="/tmp/proj")
        self.hook(SCOPE, "Notification", "s1", notification_type="permission_prompt")
        state = self.state(self.config, "s1")
        self.assertEqual(len(state["approvals"]), 1)
        self.assertEqual(state["cli_id"], "s1")
        self.assertEqual(state["workspace"], "/tmp/proj")
        self.hook(SCOPE, "Stop", "s1")
        state = self.state(self.config, "s1")
        self.assertEqual(state["turn_done"], 1)
        self.assertEqual(state["approvals"], [])
        self.assertFalse(state["closed"])
        self.hook(SCOPE, "SessionEnd", "s1")
        state = self.state(self.config, "s1")
        self.assertTrue(state["closed"])
        self.assertFalse(state["busy"])

    def test_parallel_sessions_do_not_clear_each_other(self):
        notify.install(str(self.config), SCOPE, os.getpid())
        # Session A is waiting for approval while session B makes progress
        # and finishes its turn.
        self.hook(SCOPE, "UserPromptSubmit", "session-a", cwd="/tmp/proj-a")
        self.hook(SCOPE, "Notification", "session-a", notification_type="permission_prompt")
        self.hook(SCOPE, "UserPromptSubmit", "session-b", cwd="/tmp/proj-b")
        self.hook(SCOPE, "PreToolUse", "session-b")
        self.hook(SCOPE, "PostToolUse", "session-b")
        self.hook(SCOPE, "Stop", "session-b")

        a = self.state(self.config, "session-a")
        b = self.state(self.config, "session-b")
        self.assertEqual(len(a["approvals"]), 1, "B's progress cleared A's approval")
        self.assertTrue(a["busy"])
        self.assertEqual(a["workspace"], "/tmp/proj-a")
        self.assertEqual(b["turn_done"], 1)
        self.assertEqual(b["approvals"], [])
        self.assertEqual(b["workspace"], "/tmp/proj-b")
        conn_a = notify.session_connection(self.config, {"session_id": "session-a"})
        conn_b = notify.session_connection(self.config, {"session_id": "session-b"})
        self.assertNotEqual(conn_a, conn_b)

        # The guest watcher reports both, attributed to their own session.
        events = self.watch_events(2)
        by_connection = {event["connection"]: event for event in events}
        self.assertEqual(set(by_connection), {conn_a, conn_b})
        self.assertEqual(by_connection[conn_a]["event"], "approval_requested")
        self.assertEqual(by_connection[conn_a]["cli_id"], "session-a")
        self.assertEqual(by_connection[conn_a]["workspace"], "/tmp/proj-a")
        self.assertEqual(by_connection[conn_b]["event"], "turn_completed")
        self.assertEqual(by_connection[conn_b]["cli_id"], "session-b")
        self.assertEqual(by_connection[conn_b]["workspace"], "/tmp/proj-b")
        self.assertNotEqual(by_connection[conn_a]["id"], by_connection[conn_b]["id"])

        # Only A's own progress clears A's approval; B is untouched.
        self.hook(SCOPE, "PostToolUse", "session-a")
        self.assertEqual(self.state(self.config, "session-a")["approvals"], [])
        self.assertEqual(self.state(self.config, "session-b")["turn_done"], 1)

    def start_watcher(self):
        watcher_source = (pathlib.Path(__file__).parent.parent
                          / "workbench/cli_events_watch.py").read_text()
        script = pathlib.Path(self.tmp.name) / "watch.py"
        script.write_text(f"from pathlib import Path\nROOT = Path({str(self.root)!r})\n"
                          + watcher_source)
        watcher = subprocess.Popen(
            [sys.executable, "-I", str(script),
             json.dumps({"connections": [], "heartbeat": 30, "inotify": False})],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (watcher.kill(), watcher.wait(timeout=5),
                                 watcher.stdout.close(), watcher.stderr.close()))
        return watcher

    def read_watcher_events(self, watcher, count):
        events = []
        deadline = time.time() + 10
        while len(events) < count and time.time() < deadline:
            ready, _, _ = select.select([watcher.stdout], [], [], deadline - time.time())
            if not ready:
                break
            line = watcher.stdout.readline()
            if not line:
                break
            event = json.loads(line)
            if event.get("event") != "ping":
                events.append(event)
        self.assertEqual(len(events), count, f"watcher events: {events}")
        return events

    def watch_events(self, count):
        return self.read_watcher_events(self.start_watcher(), count)

    def test_hook_without_session_identity_is_dropped(self):
        notify.install(str(self.config), SCOPE, os.getpid())
        notify.hook(SCOPE, {"hook_event_name": "Stop", "cwd": "/tmp/proj"})
        sessions = [entry.name for entry in self.root.iterdir()
                    if notify.SESSION_CONNECTION.fullmatch(entry.name)]
        self.assertEqual(sessions, [])
        # A transcript path alone still attributes the event to one session.
        notify.hook(SCOPE, {"hook_event_name": "UserPromptSubmit",
                            "transcript_path": "/tmp/t/session.jsonl", "cwd": "/tmp/proj"})
        sessions = [entry.name for entry in self.root.iterdir()
                    if notify.SESSION_CONNECTION.fullmatch(entry.name)]
        self.assertEqual(len(sessions), 1)

    def test_orphaned_hooks_remove_themselves(self):
        # Desktop died without its stop trap: the lease pid is gone.
        notify.install(str(self.config), SCOPE, dead_pid())
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.config)}):
            self.hook(SCOPE, "UserPromptSubmit", "s1", cwd="/tmp/proj")
        self.assertEqual(self.our_commands(), [])
        self.assertFalse(notify.lease_path(SCOPE).exists())
        sessions = [entry.name for entry in self.root.iterdir()
                    if notify.SESSION_CONNECTION.fullmatch(entry.name)]
        self.assertEqual(sessions, [], "orphaned hook recorded an event")

    def test_orphaned_hooks_adopt_surviving_instance(self):
        other = "desktop-0123456789abcdef01234567"
        notify.install(str(self.config), SCOPE, os.getpid())
        # A second instance sharing the config installed last, then died.
        notify.install(str(self.config), other, dead_pid())
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.config)}):
            self.hook(other, "UserPromptSubmit", "s1", cwd="/tmp/proj")
        self.assertEqual(set(self.our_commands()), {notify.hook_command(SCOPE)})
        self.assertTrue(self.state(self.config, "s1")["busy"])

    def test_session_restart_resets_stale_state_but_compact_keeps_it(self):
        notify.install(str(self.config), SCOPE, os.getpid())
        self.hook(SCOPE, "UserPromptSubmit", "s1", cwd="/tmp/proj")
        self.hook(SCOPE, "Notification", "s1", notification_type="permission_prompt")
        epoch = self.state(self.config, "s1")["epoch"]
        self.hook(SCOPE, "SessionStart", "s1", source="compact")
        state = self.state(self.config, "s1")
        self.assertEqual(len(state["approvals"]), 1)
        self.assertTrue(state["busy"])
        self.assertEqual(state["epoch"], epoch)
        # A fresh start of the same session inherits no stale approval,
        # busy flag or turn count, and rotates the epoch so the watcher
        # does not deduplicate its first turn against the previous run.
        self.hook(SCOPE, "SessionStart", "s1", source="startup")
        state = self.state(self.config, "s1")
        self.assertEqual(state["approvals"], [])
        self.assertFalse(state["busy"])
        self.assertEqual(state["turn_done"], 0)
        self.assertNotEqual(state["epoch"], epoch)

    def test_watcher_emits_turn_after_session_restart_with_new_epoch(self):
        notify.install(str(self.config), SCOPE, os.getpid())
        watcher = self.start_watcher()
        self.hook(SCOPE, "UserPromptSubmit", "s1", cwd="/tmp/proj")
        self.hook(SCOPE, "Stop", "s1")
        first = self.read_watcher_events(watcher, 1)[0]
        self.assertEqual(first["seq"], 1)

        # Restart the same session: turn_done resets to 0 under a new epoch.
        self.hook(SCOPE, "SessionStart", "s1", source="startup")
        self.hook(SCOPE, "UserPromptSubmit", "s1", cwd="/tmp/proj")
        self.hook(SCOPE, "Stop", "s1")
        second = self.read_watcher_events(watcher, 1)[0]
        self.assertEqual(second["seq"], 1)
        self.assertNotEqual(second["id"], first["id"])

    def test_hook_ignores_events_from_other_cgroup(self):
        with mock.patch.object(notify, "proc_cgroup", return_value="0::/system.slice/desktop-a.service"):
            notify.install(str(self.config), SCOPE, os.getpid())
        with mock.patch.object(notify, "proc_cgroup", return_value="0::/user.slice/terminal.scope"):
            self.hook(SCOPE, "UserPromptSubmit", "s1", cwd="/tmp/proj")
            self.hook(SCOPE, "Stop", "s1")
        sessions = [entry.name for entry in self.root.iterdir()
                    if notify.SESSION_CONNECTION.fullmatch(entry.name)]
        self.assertEqual(sessions, [])
        self.assertEqual(len(self.our_commands()), len(notify.EVENTS))

    def test_live_leases_does_not_prune_other_config_dead_lease(self):
        other_config = pathlib.Path(self.tmp.name) / "other-config"
        other_config.mkdir()
        other_scope = "desktop-0123456789abcdef01234567"
        notify.install(str(other_config), other_scope, dead_pid())
        notify.install(str(self.config), SCOPE, os.getpid())
        self.assertIsNone(notify.uninstall(SCOPE, str(self.config)))
        self.assertTrue(notify.lease_path(other_scope).exists())

    def test_orphan_hook_falls_back_to_default_claude_dir_without_env(self):
        default_dir = pathlib.Path(self.tmp.name) / "default-claude"
        default_dir.mkdir()
        notify.install(str(default_dir), SCOPE, dead_pid())
        with contextlib.suppress(OSError):
            notify.lease_path(SCOPE).unlink()
        env = dict(os.environ)
        env.pop("CLAUDE_CONFIG_DIR", None)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(notify, "default_config_dir", return_value=default_dir):
            self.hook(SCOPE, "UserPromptSubmit", "s1", cwd="/tmp/proj")
        after = json.loads((default_dir / "settings.json").read_text())
        self.assertEqual(self.our_commands(after), [])

    def test_orphan_uninstall_does_not_clobber_restarted_live_lease(self):
        notify.install(str(self.config), SCOPE, os.getpid())
        self.assertEqual(notify.uninstall(SCOPE, str(self.config), only_if_dead=True), SCOPE)
        self.assertTrue(notify.lease_path(SCOPE).exists())
        self.assertEqual(len(self.our_commands()), len(notify.EVENTS))

    def test_install_failure_rolls_back_lease(self):
        (self.config / "settings.json").write_text("{broken")
        with self.assertRaises(ValueError):
            notify.install(str(self.config), SCOPE, os.getpid())
        self.assertFalse(notify.lease_path(SCOPE).exists())

    def test_repoint_preserves_session_state_continuity(self):
        other = "desktop-0123456789abcdef01234567"
        notify.install(str(self.config), SCOPE, os.getpid())
        notify.install(str(self.config), other, os.getpid())
        self.hook(other, "UserPromptSubmit", "s1", cwd="/tmp/proj")
        self.assertEqual(notify.uninstall(other, str(self.config)), SCOPE)
        self.hook(SCOPE, "Stop", "s1")
        self.assertEqual(self.state(self.config, "s1")["turn_done"], 1)

    def test_real_home_uses_passwd_over_home_env(self):
        fake_home = pathlib.Path(self.tmp.name) / "isolated-home"
        fake_pwd = mock.Mock()
        fake_pwd.getpwuid.return_value = mock.Mock(pw_dir="/real/user/home")
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}), \
                mock.patch.dict(sys.modules, {"pwd": fake_pwd}), \
                mock.patch.object(os, "getuid", return_value=1000, create=True):
            self.assertEqual(notify.real_home(), pathlib.Path("/real/user/home"))

    def test_update_settings_retries_over_concurrent_user_edit(self):
        self.write_settings({"model": "opus"})
        edits = []

        def transform(settings):
            if not edits:
                # The user saves an edit between our read and write.
                edits.append(True)
                self.write_settings({"model": "sonnet"})
            settings["hooks"] = {}
            return settings

        notify.update_settings(self.config / "settings.json", transform)
        self.assertEqual(self.settings(), {"model": "sonnet", "hooks": {}})

    def test_install_prunes_finished_session_state(self):
        now = time.time()
        for name, state in {
            "desktop-" + "a" * 24: {"closed": True, "updated_at": now - 7200},
            "desktop-" + "b" * 24: {"closed": True, "updated_at": now},
            "desktop-" + "c" * 24: {"closed": False, "updated_at": now - 8 * 24 * 3600},
            "desktop-" + "d" * 24: {"closed": False, "updated_at": now},
        }.items():
            folder = self.root / name
            folder.mkdir(parents=True)
            (folder / "state.json").write_text(json.dumps(state))
        notify.install(str(self.config), SCOPE, os.getpid())
        remaining = {entry.name for entry in self.root.iterdir()
                     if notify.SESSION_CONNECTION.fullmatch(entry.name)}
        self.assertEqual(remaining, {"desktop-" + "b" * 24, "desktop-" + "d" * 24})


if __name__ == "__main__":
    unittest.main()
