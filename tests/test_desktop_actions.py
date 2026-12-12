"""Desktop action tests use in-memory fakes and never touch the real desktop."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nori.desktop_actions import describe, execute, parse, undo_action
from nori.store import Store


class FakeDesktop:
    def __init__(self, store=None):
        self.store = store
        self.calls = []
        self.sink = "42"
        self.volume = {"value": 0.47, "muted": True}
        self.window = {"address": "0x1234", "internal": 1, "client": 1}
        self.players = ["org.mpris.MediaPlayer2.test"]
        self.playback = {self.players[0]: "Playing"}
        self.launches = []

    async def launch(self, executable, *arguments):
        if self.store:
            row = self.store.db.execute(
                "SELECT status FROM desktop_action_receipts ORDER BY task DESC LIMIT 1"
            ).fetchone()
            self.assert_prepared = row["status"] == "prepared"
        self.launches.append((executable, arguments))
        self.calls.append(("launch", executable, arguments))

    async def default_sink(self):
        return self.sink

    async def volume_state(self, sink):
        self.calls.append(("volume_state", sink))
        return dict(self.volume)

    async def set_volume_state(self, sink, state):
        self.calls.append(("set_volume", sink, dict(state)))
        self.volume = dict(state)

    async def active_window(self):
        self.calls.append(("active_window",))
        return dict(self.window)

    async def set_fullscreen(self, internal, client):
        self.calls.append(("set_fullscreen", internal, client))
        self.window["internal"] = internal
        self.window["client"] = client

    async def media_players(self):
        return list(self.players)

    async def media_state(self, service):
        return self.playback[service]

    async def media_call(self, service, method):
        self.calls.append(("media", service, method))
        self.playback[service] = {"Play": "Playing", "Pause": "Paused",
                                  "PlayPause": "Paused" if self.playback[service] == "Playing" else "Playing",
                                  "Stop": "Stopped"}.get(method, self.playback[service])


class DesktopActionsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="nori-desktop-actions-")
        self.store = Store(Path(self.tmp.name) / "state")
        self.workspace = Path(self.tmp.name) / "workspace"
        self.workspace.mkdir()
        self.store.set("workspace", str(self.workspace))
        self.io = FakeDesktop(self.store)

    async def asyncTearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_parse_known_actions_and_rejectarbitrary_commands(self):
        self.assertEqual(parse("open Downloads"), {"kind": "open_folder", "folder": "downloads"})
        self.assertEqual(parse("open my current workspace"), {"kind": "open_folder", "folder": "workspace"})
        self.assertEqual(parse("toggle fullscreen"), {"kind": "fullscreen", "action": "toggle"})
        self.assertEqual(parse("pause the music"), {"kind": "media", "action": "pause"})
        self.assertEqual(parse("skip to next track"), {"kind": "media", "action": "next"})
        self.assertEqual(parse("set output volume to 55 percent"), {"kind": "volume", "percent": 55})
        self.assertEqual(parse("launch terminal"), {"kind": "launch", "app": "terminal"})
        self.assertIsNone(parse("run rm -rf /"))
        self.assertIsNone(parse("set volume to 101%"))
        self.assertIsNone(parse("open /etc"))

    def test_descriptions_mark_irreversible_actions(self):
        self.assertIn("cannot be undone", describe({"kind": "launch", "app": "browser"}))
        self.assertIn("cannot be undone", describe({"kind": "media", "action": "next"}))
        self.assertIn("restore", describe({"kind": "volume", "percent": 50}))
        self.assertIn("restore", describe({"kind": "fullscreen", "action": "toggle"}))

    async def test_volume_receipt_is_created_before_change_and_undo_restores_exact_state(self):
        result, _ = await execute({"kind": "volume", "percent": 80}, self.store, 1, tools=self.io)
        self.assertEqual(result, "Set output volume to 80%.")
        self.assertEqual(self.io.volume, {"value": 0.8, "muted": False})
        receipt = self.store.db.execute("SELECT * FROM desktop_action_receipts WHERE task=1").fetchone()
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["before_state"], '{"muted": true, "value": 0.47}')

        message = await undo_action({"kind": "volume", "percent": 80}, self.store, 1, tools=self.io)
        self.assertIn("Restored", message)
        self.assertEqual(self.io.volume, {"value": 0.47, "muted": True})
        with self.assertRaisesRegex(ValueError, "no completed"):
            await undo_action({"kind": "volume", "percent": 80}, self.store, 1, tools=self.io)

    async def test_volume_conflict_is_preserved(self):
        await execute({"kind": "volume", "percent": 80}, self.store, 2, tools=self.io)
        self.io.volume = {"value": 0.35, "muted": False}
        with self.assertRaisesRegex(ValueError, "changed"):
            await undo_action({"kind": "volume", "percent": 80}, self.store, 2, tools=self.io)
        self.assertEqual(self.io.volume["value"], 0.35)

    async def test_volume_undo_verifies_an_inverse_that_landed_before_interruption(self):
        plan={"kind":"volume","percent":80}
        await execute(plan,self.store,2,tools=self.io)
        setter=self.io.set_volume_state

        class Interrupted(BaseException):
            pass

        async def interrupted(*args):
            await setter(*args)
            raise Interrupted()

        with patch.object(self.io,"set_volume_state",side_effect=interrupted):
            with self.assertRaises(Interrupted):
                await undo_action(plan,self.store,2,tools=self.io,recovery=True)
        with patch.object(self.io,"set_volume_state",side_effect=AssertionError("replayed inverse")):
            result=await undo_action(plan,self.store,2,tools=self.io,recovery=True)
        self.assertIn("Restored",result)
        self.assertEqual(self.io.volume,{"value":0.47,"muted":True})

    async def test_fullscreen_receipt_undo_and_conflict_preservation(self):
        await execute({"kind": "fullscreen", "action": "toggle"}, self.store, 3, tools=self.io)
        self.assertEqual(self.io.window, {"address": "0x1234", "internal": 2, "client": 2})
        await undo_action({"kind": "fullscreen", "action": "toggle"}, self.store, 3, tools=self.io)
        self.assertEqual(self.io.window, {"address": "0x1234", "internal": 1, "client": 1})

        await execute({"kind": "fullscreen", "action": "toggle"}, self.store, 4, tools=self.io)
        self.io.window["address"] = "0x9999"
        with self.assertRaisesRegex(ValueError, "changed"):
            await undo_action({"kind": "fullscreen", "action": "toggle"}, self.store, 4, tools=self.io)
        self.assertEqual(self.io.window["address"], "0x9999")

    async def test_media_play_pause_is_reversible_and_track_skip_is_not(self):
        await execute({"kind": "media", "action": "pause"}, self.store, 5, tools=self.io)
        self.assertEqual(self.io.playback[self.io.players[0]], "Paused")
        await undo_action({"kind": "media", "action": "pause"}, self.store, 5, tools=self.io)
        self.assertEqual(self.io.playback[self.io.players[0]], "Playing")

        await execute({"kind": "media", "action": "next"}, self.store, 6, tools=self.io)
        with self.assertRaisesRegex(ValueError, "cannot be undone"):
            await undo_action({"kind": "media", "action": "next"}, self.store, 6, tools=self.io)

    async def test_launch_receipt_is_prepared_first_and_launch_cannot_be_reversed(self):
        await execute({"kind": "launch", "app": "calculator"}, self.store, 7, tools=self.io)
        self.assertTrue(self.io.assert_prepared)
        self.assertEqual(self.io.launches, [("omacalc", ())])
        with self.assertRaisesRegex(ValueError, "cannot be undone"):
            await undo_action({"kind": "launch", "app": "calculator"}, self.store, 7, tools=self.io)

    async def test_workspace_open_uses_only_approved_workspace(self):
        await execute({"kind": "open_folder", "folder": "workspace"}, self.store, 8, tools=self.io)
        self.assertEqual(self.io.launches, [("xdg-open", (str(self.workspace),))])
        self.store.set("workspace", "/")
        with self.assertRaises(ValueError):
            await execute({"kind": "open_folder", "folder": "workspace"}, self.store, 9, tools=self.io)
        self.assertEqual(len(self.io.launches), 1)


if __name__ == "__main__":
    unittest.main()
