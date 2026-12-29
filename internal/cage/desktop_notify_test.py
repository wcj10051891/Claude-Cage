import importlib.util
import json
import pathlib
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    "desktop_notify", pathlib.Path(__file__).with_name("desktop-notify.py"))
notify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notify)


class DesktopNotifyTest(unittest.TestCase):
    def test_install_merges_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = pathlib.Path(tmp)
            (config / "settings.json").write_text(json.dumps({
                "model": "opus",
                "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]},
            }))
            notify.install(str(config), "desktop-default")
            first = json.loads((config / "settings.json").read_text())
            notify.install(str(config), "desktop-default")
            second = json.loads((config / "settings.json").read_text())
            self.assertEqual(first, second)
            self.assertEqual(second["model"], "opus")
            stop = second["hooks"]["Stop"]
            commands = [h["command"] for g in stop for h in g["hooks"]]
            self.assertIn("mine", commands)
            self.assertEqual(sum("desktop-notify.py" in c for c in commands), 1)
            for event in notify.EVENTS:
                self.assertIn(event, second["hooks"])

    def test_install_refuses_invalid_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = pathlib.Path(tmp)
            (config / "settings.json").write_text("[]")
            with self.assertRaises(ValueError):
                notify.install(str(config), "desktop-default")

    def test_hook_records_turn_and_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            notify.ROOT = pathlib.Path(tmp)
            notify.hook("desktop-default", {"hook_event_name": "UserPromptSubmit",
                                            "session_id": "s1", "cwd": "/tmp/proj"})
            notify.hook("desktop-default", {"hook_event_name": "Notification",
                                            "notification_type": "permission_prompt"})
            state = json.loads((pathlib.Path(tmp) / "desktop-default/state.json").read_text())
            self.assertEqual(len(state["approvals"]), 1)
            notify.hook("desktop-default", {"hook_event_name": "Stop"})
            state = json.loads((pathlib.Path(tmp) / "desktop-default/state.json").read_text())
            self.assertEqual(state["turn_done"], 1)
            self.assertEqual(state["approvals"], [])
            self.assertFalse(state["closed"])


if __name__ == "__main__":
    unittest.main()
