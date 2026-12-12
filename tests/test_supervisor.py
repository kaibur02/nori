"""Supervisor behavior tests with isolated state and no real providers or audio."""

import asyncio
import json
import signal
import sys
import tempfile
import textwrap
import time
import unittest
import wave
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from nori import catalog, intents, providers
from nori.capabilities import Workspace
from nori.store import Store
from nori.supervisor import Supervisor, unpack
from nori.voice import Voice


VALUE_TEST_FAILURE = "FAIL: test_value (test_app.ValueTest.test_value)\nAssertionError: 3 != 2\n"
VALUE_TEST_SUCCESS = "Ran 1 test in 0.001s\n\nOK\n"


class FakeVoice:
    capture_seconds = 45

    def __init__(self):
        self.calls = []
        self.transcript = "", False

    async def speak(self, text):
        self.calls.append(("speak", text))

    async def start(self, *, bounded=True):
        self.calls.append(("start",))

    async def finish(self):
        self.calls.append(("finish",))
        return self.transcript

    async def cancel(self):
        self.calls.append(("cancel",))

    async def close(self):
        self.calls.append(("close",))


class UnpackCase(unittest.TestCase):
    def test_leading_object_is_accepted_with_trailing_text_or_fences(self):
        body = {"edits": {"a.py": "x = '{'\n"}, "result": "ok"}
        text = json.dumps(body)
        for reply in (text, "  " + text + "\n", text + "\nDone.", text + " {not json}",
                      "```json\n" + text + "\n```", "```\n" + text + "\n```\nNote.",
                      "Here you go:\n```json\n" + text + "\n```"):
            with self.subTest(reply=reply[:40]):
                self.assertEqual(unpack(reply), body)

    def test_ambiguous_or_missing_results_have_readable_errors(self):
        one, two = json.dumps({"a": 1}), json.dumps({"b": 2})
        for reply, message in ((one + two, "more than one"), (one + "\n```\n" + two, "more than one"),
                               (one + " [1, 2]", "more than one"), ("", "did not contain"),
                               ("[1]", "did not contain"), ("Sorry, no.", "did not contain"),
                               ('{"a": ', "not valid JSON"), ("```json\n{oops}\n```", "not valid JSON")):
            with self.subTest(reply=reply[:40]):
                with self.assertRaisesRegex(ValueError, message) as caught:
                    unpack(reply)
                self.assertNotIn("Extra data", str(caught.exception))


class SupervisorCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="nori-supervisor-test-")
        self.base = Path(self.temp.name)
        self.state = self.base / "state"
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.store = Store(self.state)
        self.store.set("workspace", str(self.workspace))
        self.store.set("muted", True)
        self.voice = FakeVoice()
        self.events = []
        self.infer_calls = []
        self.infer_impl = None

        async def infer(provider, instruction, strong, max_output):
            call = (provider, instruction, strong, max_output)
            self.infer_calls.append(call)
            if self.infer_impl:
                return await self.infer_impl(*call)
            return json.dumps({"kind": "chat", "reply": "A blue moon is the second full moon in a month."}), None, "fake"

        async def quota(provider):
            return "fake quota"

        self.supervisor = Supervisor(self.store, self.events.append, self.voice, infer, quota)

    async def asyncTearDown(self):
        await self.supervisor.close()
        self.store.db.close()
        self.temp.cleanup()

    async def request_local_note(self, content):
        await self.supervisor.request("create a note saying " + content)
        self.assertIsNotNone(self.supervisor.pending)
        return self.supervisor.pending

    async def approve(self, token):
        await self.supervisor.approve(token)
        if self.supervisor.worker:
            try:
                await self.supervisor.worker
            except asyncio.CancelledError:
                pass

    def reopen(self):
        infer,quota=self.supervisor.infer,self.supervisor.quota
        self.store.db.close()
        self.store=Store(self.state)
        self.supervisor=Supervisor(self.store,self.events.append,self.voice,infer,quota)
        self.events.clear()
        self.supervisor.recover()

    async def test_key_press_and_release_prepare_the_provider_without_a_model_call(self):
        prepared = []
        core = self.supervisor
        core.prepare = prepared.append
        await core.press()
        self.assertEqual(prepared, [core.provider])
        await core.release()
        self.assertEqual(prepared, [core.provider, core.provider])
        self.assertEqual(self.infer_calls, [])

    async def test_provider_preparation_is_skipped_where_model_calls_are_refused(self):
        prepared = []
        core = self.supervisor
        core.prepare = prepared.append
        self.store.set("reversible_only", True)
        await core.press()
        await core.release()
        core.warm_model()
        self.assertEqual(prepared, [])
        self.store.set("reversible_only", False)
        core.allowed_actions = {"note"}
        core.warm_model()
        self.assertEqual(prepared, [])

    async def test_a_failing_provider_preparation_cannot_break_capture(self):
        def broken(provider):
            raise RuntimeError("no event loop")

        core = self.supervisor
        core.prepare = broken
        await core.press()
        self.assertTrue(core.capturing)
        await core.release()

    async def test_workspace_lookup_creates_no_task_or_provider_call(self):
        quota_calls = []

        async def quota(provider):
            quota_calls.append(provider)

        self.supervisor.quota = quota
        for value in ('', '  \t'):
            result = await self.supervisor.dispatch('workspace', value)
            self.assertEqual(result, {'workspace': str(self.workspace)})
            self.assertIsNone(self.supervisor.foreground)
        for table in ('tasks', 'memory', 'budget'):
            self.assertEqual(self.store.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)
        self.assertEqual(self.infer_calls, [])
        self.assertEqual(quota_calls, [])
        self.assertEqual(self.events, [])

        target = self.base / 'another workspace'
        target.mkdir()
        with patch('nori.intents.Path.home', return_value=self.base):
            await self.supervisor.dispatch('workspace', str(target))
            await self.supervisor.foreground
        number, token, _ = self.supervisor.pending
        self.assertEqual(self.store.task(number)['status'], 'proposed')
        self.assertEqual(await self.supervisor.dispatch('workspace'), {'workspace': str(self.workspace)})
        self.assertEqual(self.supervisor.pending[1], token)
        await self.approve(token)
        self.assertEqual(await self.supervisor.dispatch('workspace'), {'workspace': str(target)})

    async def test_note_requires_approval_and_approval_executes_once(self):
        number, token, _ = await self.request_local_note("approval marker")
        row = self.store.task(number)
        filename = json.loads(row["plan"])["file"]
        self.assertEqual(row["status"], "proposed")
        self.assertFalse((self.workspace / filename).exists())
        self.assertEqual(self.infer_calls, [])

        await self.approve(token)
        self.assertEqual(self.store.task(number)["status"], "completed")
        self.assertEqual((self.workspace / filename).read_text(), "approval marker\n")
        await self.supervisor.approve(token)
        self.assertEqual((self.workspace / filename).read_text(), "approval marker\n")
        self.assertEqual(self.infer_calls, [])

    async def test_companion_note_contract_survives_unrelated_catalog_match(self):
        request = "Jot this down for me: Bring the blue folder."
        content = "Bring the blue folder."

        async def infer(provider, prompt, strong, limit):
            self.assertIn('{"kind":"note","content":"the exact note body"}', prompt)
            self.assertIn("Catalog matches are hints.", prompt)
            inputs = json.loads(prompt.split("\n", 1)[1])
            self.assertEqual(inputs["top_catalog_match"]["id"], "desktop.folder")
            return json.dumps({"kind": "note", "content": content}), 42, "fixture"

        self.infer_impl = infer
        await self.supervisor.request(request)
        row = self.store.task(1)
        self.assertEqual(row["status"], "proposed", row["result"])
        plan = json.loads(row["plan"])
        self.assertEqual((plan["kind"], plan["content"]), ("note", content))
        self.assertFalse((self.workspace / plan["file"]).exists())
        self.assertEqual(len(self.infer_calls), 1)

    async def test_companion_usage_contract_uses_active_provider_without_argument(self):
        request = "How much of my model allowance have I consumed?"
        self.supervisor.provider = "claude"

        async def infer(provider, prompt, strong, limit):
            self.assertIn('return {"kind":"usage"}', prompt)
            self.assertIn("Nori looks up the active provider automatically.", prompt)
            return '{"kind":"usage"}', 42, "fixture"

        self.infer_impl = infer
        with patch.object(self.supervisor, "quota", return_value="fixture quota") as quota:
            await self.supervisor.request(request)
        row = self.store.task(1)
        self.assertEqual(row["status"], "answered", row["result"])
        self.assertEqual(json.loads(row["plan"])["kind"], "usage")
        self.assertIn("fixture quota", row["result"])
        quota.assert_awaited_once_with("claude")
        self.assertEqual(len(self.infer_calls), 1)

    async def test_ambient_noise_and_unreliable_transcripts_cannot_approve(self):
        core = self.supervisor
        number, token, _ = await self.request_local_note("unsafe voice approval marker")
        note = self.workspace / json.loads(self.store.task(number)["plan"])["file"]
        await core.dispatch("proposal-shown", token)

        # Simulate a decoder mishearing quiet background noise as an unscored yes.
        noise = np.random.default_rng(0).normal(0, 0.01, 16_000).astype(np.float32)
        recognizer = Mock()
        recognizer.create_stream.return_value.result = Mock(text="Yes.", tokens=["yes"], ys_log_probs=[])
        voice = Voice()
        with patch.object(voice, "_get_recognizer", return_value=recognizer):
            ambient_transcript = voice._transcribe(noise)

        with patch.object(core, "confirm_voice_visibility", return_value=True) as confirm:
            for case, transcript in (
                ("ambient noise", ambient_transcript),
                ("low-confidence yes", ("Yes.", False)),
                ("empty transcript", ("", True)),
            ):
                with self.subTest(case=case):
                    self.voice.transcript = transcript
                    await core.dispatch("press", "")
                    await core.dispatch("release", "")
                    if core.foreground:
                        await core.foreground
                    row = self.store.task(number)
                    self.assertEqual((row["status"], row["attempts"]), ("proposed", 0))
                    self.assertEqual(core.pending[1], token)
                    self.assertFalse(note.exists())
            confirm.assert_not_awaited()

    async def test_double_click_on_approval_card_executes_action_once(self):
        core = self.supervisor
        number, token, _ = await self.request_local_note("double click marker")
        note = self.workspace / json.loads(self.store.task(number)["plan"])["file"]
        await core.dispatch("proposal-shown", token)

        async def click():
            await core.dispatch("approve", token)
            return core.worker

        with patch.object(core, "execute", wraps=core.execute) as execute:
            worker, duplicate_worker = await asyncio.gather(click(), click())
            self.assertIsNotNone(worker)
            self.assertIs(duplicate_worker, worker)
            await worker
            await core.dispatch("approve", token)
            self.assertIsNone(core.worker)
            self.assertEqual(execute.await_count, 1)

        row = self.store.task(number)
        self.assertEqual((row["status"], row["attempts"]), ("completed", 1))
        self.assertEqual(note.read_text(), "double click marker\n")

    async def test_voice_approval_needs_rendered_card_confidence_and_live_overlay(self):
        core = self.supervisor
        number, token, _ = await self.request_local_note("voice approval marker")
        filename = json.loads(self.store.task(number)["plan"])["file"]
        note = self.workspace / filename
        self.voice.transcript = "Yes.", True

        # A proposal issued to the overlay during the same capture cannot count.
        await core.press()
        await core.dispatch("proposal-shown", token)
        await core.release()
        await core.foreground
        self.assertFalse(note.exists())

        self.voice.transcript = "Yes.", False
        await core.press()
        await core.release()
        await core.foreground
        self.assertEqual(core.event["notice"], "Please use the Approve button to confirm.")
        self.assertFalse(note.exists())

        # The overlay rendered this card but now stops answering.
        self.voice.transcript = "Yes.", True
        with patch("nori.supervisor.VOICE_CHECK_SECONDS", 0.01):
            await core.press()
            await core.release()
            await core.foreground
        stale_nonce = next(event["voice_check"] for event in reversed(self.events) if "voice_check" in event)
        self.assertEqual(self.store.task(number)["status"], "proposed")
        self.assertFalse(note.exists())

        challenge = asyncio.Event()

        def render(event):
            self.events.append(event)
            if "voice_check" in event:
                challenge.set()

        core.emit = render
        await core.press()
        releasing = asyncio.create_task(core.release())
        await asyncio.wait_for(challenge.wait(), 1)
        await core.dispatch("voice-ready", stale_nonce)
        self.assertFalse(releasing.done())
        await core.dispatch("voice-ready", self.events[-1]["voice_check"])
        await releasing
        await core.foreground
        await core.worker
        self.assertEqual(note.read_text(), "voice approval marker\n")
        self.assertEqual(self.store.task(number)["status"], "completed")

    async def test_voice_capture_repeats_and_lost_release_are_bounded(self):
        core = self.supervisor
        await core.release()
        await core.press()
        await core.press()
        self.assertEqual(self.voice.calls, [("start",)])
        await core.capture_timeout(core.record_generation)
        await core.release()
        self.assertEqual(self.voice.calls, [("start",), ("cancel",)])
        self.assertFalse(core.capturing)
        self.assertIsNone(core.record_guard)

    async def test_f9_taps_latch_capture_and_then_submit_once(self):
        core = self.supervisor
        self.voice.transcript = "hello", False
        with patch.object(core, "submit") as submit:
            await core.dispatch("press", issued=1_000_000_000)
            self.assertTrue(core.capturing)
            self.assertEqual(self.voice.calls, [("start",)])
            await core.dispatch("release", issued=1_100_000_000)
            self.assertTrue(core.capturing)
            # A tap-started capture waits for the second tap, but a lost tap cannot leave the mic open forever.
            self.assertIsNotNone(core.record_guard)
            self.assertEqual(self.voice.calls, [("start",)])
            submit.assert_not_awaited()

            await core.dispatch("press", issued=51_000_000_000)
            self.assertTrue(core.capturing)
            await core.dispatch("release", issued=51_100_000_000)
            await core.dispatch("release", issued=51_150_000_000)
            self.assertFalse(core.capturing)
            self.assertEqual(self.voice.calls, [("start",), ("finish",)])
            submit.assert_awaited_once_with("hello", "voice", None, core.record_generation)

    async def test_tap_started_capture_closes_itself_if_the_second_tap_never_comes(self):
        core = self.supervisor
        with patch("nori.supervisor.F9_LATCH_SECONDS", 0.01):
            await core.dispatch("press", issued=1_000_000_000)
            await core.dispatch("release", issued=1_100_000_000)
            self.assertTrue(core.capturing)
            await asyncio.sleep(0.1)
        self.assertFalse(core.capturing)
        self.assertEqual(self.voice.calls, [("start",), ("cancel",)])
        self.assertEqual(core.event["phase"], "report")

    async def test_spoken_approval_phrasings_never_cancel_the_proposal_or_reach_the_model(self):
        core = self.supervisor
        number, token, _ = await self.request_local_note("phrase marker")
        for phrase in ("Yes, I approve.", "I approve", "yes please approve it", "Okay, go ahead!"):
            with self.subTest(phrase=phrase):
                self.infer_calls.clear()
                await core.request(phrase, "voice", None)
                self.assertEqual(core.pending[0], number)
                self.assertEqual(self.store.task(number)["status"], "proposed")
                self.assertEqual(core.event["notice"], "Please use the Approve button to confirm.")
                self.assertEqual(self.infer_calls, [])
        self.assertFalse((self.workspace / json.loads(self.store.task(number)["plan"])["file"]).exists())

    async def test_spoken_approval_without_a_proposal_says_nothing_matches(self):
        await self.supervisor.request("Yes, I approve.", "voice", None)
        self.assertEqual(self.infer_calls, [])
        self.assertIn("no matching approval", self.supervisor.event["text"])

    async def test_f9_hold_submits_on_release(self):
        core = self.supervisor
        self.voice.transcript = "hello", False
        with patch.object(core, "submit") as submit:
            await core.dispatch("press", issued=1_000_000_000)
            self.assertEqual(self.voice.calls, [("start",)])
            submit.assert_not_awaited()
            await core.dispatch("release", issued=1_500_000_000)
            self.assertFalse(core.capturing)
            self.assertEqual(self.voice.calls, [("start",), ("finish",)])
            submit.assert_awaited_once_with("hello", "voice", None, core.record_generation)

    async def test_f9_tap_hold_boundary(self):
        core = self.supervisor
        for duration, latched in ((399_999_999, True), (400_000_000, True), (400_000_001, False)):
            with self.subTest(duration_ns=duration):
                await core.dispatch("press", issued=1_000_000_000)
                await core.dispatch("release", issued=1_000_000_000 + duration)
                self.assertEqual(core.capturing, latched)
                await core.dispatch("dismiss")

    async def test_f9_hold_finishes_a_latched_capture(self):
        core = self.supervisor
        await core.dispatch("press", issued=1_000_000_000)
        await core.dispatch("release", issued=1_100_000_000)
        await core.dispatch("press", issued=2_000_000_000)
        await core.dispatch("release", issued=2_500_000_000)
        self.assertFalse(core.capturing)
        self.assertEqual(self.voice.calls, [("start",), ("finish",)])

    async def test_f9_dismissal_and_lost_release_reset_the_gesture(self):
        core = self.supervisor
        await core.dispatch("press", issued=1_000_000_000)
        await core.dispatch("release", issued=1_100_000_000)
        await core.dispatch("dismiss")
        await core.dispatch("press", issued=2_000_000_000)
        await core.capture_timeout(core.record_generation)
        await core.dispatch("release", issued=50_000_000_000)
        self.assertFalse(core.capturing)
        await core.dispatch("press", issued=51_000_000_000)
        await core.dispatch("release", issued=51_100_000_000)
        self.assertTrue(core.capturing)
        self.assertEqual(self.voice.calls, [("start",), ("cancel",), ("start",), ("cancel",), ("start",)])

    async def test_interrupted_transcription_cannot_submit_after_dismissal(self):
        core = self.supervisor
        transcribing = asyncio.Event()
        resume = asyncio.Event()

        async def finish():
            transcribing.set()
            await resume.wait()
            return "create a note saying abandoned", True

        await core.press()
        with patch.object(self.voice, "finish", finish):
            releasing = asyncio.create_task(core.release())
            await asyncio.wait_for(transcribing.wait(), 1)
            await core.dispatch("dismiss")
            resume.set()
            await releasing
        self.assertFalse(core.transcribing)
        self.assertIsNone(core.foreground)
        self.assertIsNone(core.pending)
        self.assertEqual(core.event["phase"], "hidden")

    async def test_hiding_overlay_keeps_worker_running_and_delivers_saved_report(self):
        core = self.supervisor
        started = asyncio.Event()
        finish = asyncio.Event()

        async def execute(number, plan, request):
            started.set()
            await finish.wait()
            return "Demo job finished.", "Finished while the tile was hidden."

        with patch.object(core, "execute", execute), patch("nori.desk_check.enabled", return_value=True):
            number = (await core.dispatch("desk-demo-job"))["task"]
            worker = core.worker
            await asyncio.wait_for(started.wait(), 1)
            await core.dispatch("hide-overlay")
            self.assertEqual(self.events[-1]["phase"], "hide-overlay")
            self.assertIs(core.worker, worker)
            self.assertEqual(self.store.task(number)["status"], "running")
            finish.set()
            await worker

        report = self.events[-1]
        self.assertEqual((report["phase"], report["text"], report["receipt"]),
                         ("report", "Demo job finished.", str(number)))
        self.assertEqual(self.store.task(number)["status"], "completed")
        await core.dispatch("hide-overlay")
        await core.dispatch("seen", report["receipt"])
        self.assertEqual(self.store.task(number)["reported"], 1)
        self.assertIn("Finished while the tile was hidden.", self.store.describe(number))

    async def test_hiding_overlay_keeps_foreground_request_running(self):
        core = self.supervisor
        started = asyncio.Event()
        finish = asyncio.Event()

        async def infer(*args):
            started.set()
            await finish.wait()
            return json.dumps({"kind": "chat", "reply": "Blue moons are unusual."}), None, "fake"

        self.infer_impl = infer
        await core.dispatch("text", "Tell me about blue moons")
        foreground = core.foreground
        await asyncio.wait_for(started.wait(), 1)
        await core.dispatch("hide-overlay")
        self.assertEqual(self.events[-1]["phase"], "hide-overlay")
        self.assertIs(core.foreground, foreground)
        finish.set()
        await foreground
        self.assertEqual(self.events[-1]["text"], "Blue moons are unusual.")

    async def test_hiding_overlay_preserves_pending_approval(self):
        core = self.supervisor
        pending = await self.request_local_note("hidden approval marker")
        number, token, _ = pending
        await core.dispatch("proposal-shown", token)
        voice_check = asyncio.create_task(core.confirm_voice_visibility(token))
        await asyncio.sleep(0)
        nonce = self.events[-1]["voice_check"]

        await core.dispatch("hide-overlay")
        await core.dispatch("voice-ready", nonce)
        self.assertFalse(await voice_check)
        self.assertEqual(self.events[-1]["phase"], "hide-overlay")
        self.assertEqual(core.pending, pending)
        self.assertEqual((self.store.task(number)["status"], self.store.task(number)["attempts"]), ("proposed", 0))
        await core.dispatch("panel")
        self.assertEqual((self.events[-1]["phase"], self.events[-1]["proposal"]), ("panel", token))
        await self.approve(token)
        self.assertEqual(self.store.task(number)["status"], "completed")

    async def test_hiding_overlay_preserves_capture_transcription_and_playback(self):
        core = self.supervisor
        self.store.set("muted", False)
        transcribing = asyncio.Event()
        finish_capture = asyncio.Event()
        playing = asyncio.Event()
        finish_speech = asyncio.Event()

        async def finish():
            transcribing.set()
            await finish_capture.wait()
            return "hi nori", False

        async def speak(text):
            playing.set()
            await finish_speech.wait()

        with patch.object(self.voice, "finish", finish), patch.object(self.voice, "speak", speak):
            await core.dispatch("press", issued=1_000_000_000)
            await core.dispatch("release", issued=1_100_000_000)
            generation = core.record_generation
            await core.dispatch("hide-overlay")
            self.assertTrue(core.capturing)
            self.assertTrue(core.f9_latched)
            self.assertEqual(core.record_generation, generation)
            self.assertEqual(self.voice.calls, [("start",)])

            await core.dispatch("press", issued=2_000_000_000)
            releasing = asyncio.create_task(core.dispatch("release", issued=2_100_000_000))
            await asyncio.wait_for(transcribing.wait(), 1)
            await core.dispatch("hide-overlay")
            self.assertTrue(core.transcribing)
            self.assertEqual(core.record_generation, generation)
            finish_capture.set()
            await releasing
            await core.foreground
            await asyncio.wait_for(playing.wait(), 1)
            self.assertEqual(self.events[-1]["phase"], "report")

            speech = core.speech
            await core.dispatch("hide-overlay")
            self.assertIs(core.speech, speech)
            finish_speech.set()
            await speech

    async def test_reversible_only_declines_unrestorable_effects_before_dispatch(self):
        await self.supervisor.request('turn on reversible-only mode')
        self.assertTrue((await self.supervisor.dispatch('state'))['reversible_only'])
        with (patch('nori.supervisor.desktop_actions.execute') as desktop,
              patch('nori.supervisor.run_checks') as checks,
              patch.object(self.supervisor, 'quota') as quota):
            for request in ('open calculator', 'open Downloads', 'next track', 'pause music',
                            'set volume to 50%', 'toggle fullscreen', 'run tests', 'fix app.py',
                            'review app.py', 'switch to claude', 'use workspace /nonexistent',
                            'tell me a short story'):
                with self.subTest(request=request):
                    await self.supervisor.request(request)
                    self.assertIsNone(self.supervisor.pending)
                    self.assertIn('Reversible-only mode declined', self.supervisor.event['text'])
            await self.supervisor.request('show usage')
            self.assertIn('Local ledger usage', self.supervisor.detail)
            desktop.assert_not_called()
            checks.assert_not_called()
            quota.assert_not_called()
        self.assertEqual(self.infer_calls, [])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM budget').fetchone()[0], 0)

        number, token, _ = await self.request_local_note('reversible note')
        await self.approve(token)
        note = self.workspace / f'note-{number}.txt'
        self.assertEqual(note.read_text(), 'reversible note\n')
        await self.supervisor.request(f'read {note.name}')
        await self.approve(self.supervisor.pending[1])
        self.assertIn('reversible note', self.supervisor.detail)
        await self.supervisor.request(f'undo task {number}')
        await self.approve(self.supervisor.pending[1])
        self.assertFalse(note.exists())
        self.assertEqual(self.store.task(number)['status'], 'reverted')
        self.assertEqual(await self.supervisor.dispatch('reversible-only', 'off'), {'reversible_only': False})
        await self.supervisor.request('open calculator')
        self.assertIsNotNone(self.supervisor.pending)

    async def test_reversible_only_rechecks_old_approval_continue_and_restart(self):
        await self.supervisor.request('open calculator')
        launch, token, _ = self.supervisor.pending
        await self.supervisor.dispatch('reversible-only', 'on')
        with patch('nori.supervisor.desktop_actions.execute') as desktop:
            await self.approve(token)
            desktop.assert_not_called()
        self.assertEqual(self.store.task(launch)['status'], 'blocked')
        self.assertEqual(self.store.task(launch)['attempts'], 0)

        plan = {'kind': 'edit', 'paths': ['app.py'], 'root': str(self.workspace), 'provider': 'codex'}
        paused = self.store.new('fix app.py', 'codex', plan, 'paused')
        await self.supervisor.request(f'continue task {paused}')
        self.assertIsNone(self.supervisor.pending)
        self.assertIn('Reversible-only mode declined', self.supervisor.event['text'])
        await self.supervisor.dispatch('reversible-only', 'off')
        await self.supervisor.request(f'continue task {paused}')
        continuation, token, _ = self.supervisor.pending
        await self.supervisor.dispatch('reversible-only', 'on')
        await self.approve(token)
        self.assertEqual(self.store.task(continuation)['status'], 'blocked')
        self.assertEqual(self.store.task(paused)['status'], 'paused')

        queued = self.store.new('fix app.py', 'codex', plan)
        self.assertTrue(self.supervisor.queue(queued, 'proposed'))
        await self.supervisor.close()
        self.reopen()
        if self.supervisor.worker:
            await self.supervisor.worker
        self.assertTrue(self.supervisor.reversible_only())
        self.assertEqual(self.store.task(queued)['status'], 'blocked')
        self.assertEqual(self.store.model_calls(queued), 0)
        self.assertEqual(self.infer_calls, [])

    async def test_qualified_paths_are_blocked_instead_of_rewritten(self):
        sibling = self.base / "sibling project"
        sibling.mkdir()
        external = sibling / "marker.txt"
        external.write_text("outside workspace")
        for number, path in enumerate((str(external), f'"{external}"', "../sibling project/marker.txt", "~/marker.txt",
                                       "C:/sibling/marker.txt"), start=1):
            with self.subTest(path=path):
                await self.supervisor.request(f"fix {path}")
                self.assertIsNone(self.supervisor.pending)
                self.assertEqual(self.store.task(number)["status"], "blocked")
                self.assertIn("inside the selected workspace", self.store.task(number)["result"])

        # A path approved by name can still be a symlink to an external file.
        (self.workspace / "marker.txt").symlink_to(external)
        await self.supervisor.request("fix marker.txt")
        number, token, _ = self.supervisor.pending
        await self.approve(token)
        self.assertEqual(self.store.task(number)["status"], "blocked")
        self.assertEqual(self.infer_calls, [])
        self.assertEqual(external.read_text(), "outside workspace")

        (self.workspace / "local marker.txt").write_text("inside workspace")
        await self.supervisor.request('read "local marker.txt"')
        number, token, _ = self.supervisor.pending
        await self.approve(token)
        self.assertEqual(self.store.task(number)["result"], "inside workspace")

    async def test_specialist_cannot_write_a_second_unapproved_file(self):
        approved = self.workspace / "approved.txt"
        approved.write_text("original")

        async def outside_scope(*_):
            return json.dumps({"edits": {"approved.txt": "changed", "extra.txt": "unapproved"}}), 100, "fake"

        self.infer_impl = outside_scope
        await self.supervisor.request("fix approved.txt")
        number, token, _ = self.supervisor.pending
        await self.approve(token)
        self.assertEqual(self.store.task(number)["status"], "blocked")
        self.assertIn("outside its scope", self.store.task(number)["result"])
        self.assertEqual(approved.read_text(), "original")
        self.assertFalse((self.workspace / "extra.txt").exists())

    async def test_stale_approval_and_correction_do_not_run_old_action(self):
        first_number, first_token, _ = await self.request_local_note("old text")
        second_number, second_token, _ = await self.request_local_note("corrected text")
        first = json.loads(self.store.task(first_number)["plan"])["file"]
        second = json.loads(self.store.task(second_number)["plan"])["file"]
        self.assertEqual(self.store.task(first_number)["status"], "cancelled")
        await self.supervisor.approve(first_token)
        self.assertFalse((self.workspace / first).exists())
        self.assertFalse((self.workspace / second).exists())
        await self.approve(second_token)
        self.assertEqual((self.workspace / second).read_text(), "corrected text\n")

    async def test_dictation_correction_approval_and_undo(self):
        await self.supervisor.request("ask claude to take a note.")
        self.assertIsNone(self.supervisor.pending)
        await self.supervisor.request("Open the browser!")
        first, stale, _ = self.supervisor.pending
        self.assertEqual(self.store.task(first)["provider"], "claude")
        self.assertEqual(json.loads(self.store.task(first)["plan"])["kind"], "note")
        content = "Buy milk, eggs, and flour!"
        await self.supervisor.request("Actually, make it say " + content)
        number, token, _ = self.supervisor.pending
        self.assertIn(content, self.events[-1]["details"])
        self.assertEqual(self.store.task(number)["provider"], "claude")
        await self.approve(stale)
        self.assertEqual(list(self.workspace.iterdir()), [])
        await self.approve(token)
        path = self.workspace / f"note-{number}.txt"
        self.assertEqual(path.read_text(), content + "\n")
        await self.supervisor.request(f"undo task {number}")
        await self.approve(self.supervisor.pending[1])
        self.assertFalse(path.exists())
        self.assertEqual(self.store.task(number)["status"], "reverted")
        self.assertEqual(self.infer_calls, [])

    async def test_cancel_during_dictation(self):
        await self.supervisor.request("take a note")
        await self.supervisor.request("never mind")
        self.assertEqual(self.events[-1]["text"], "Note cancelled.")
        self.assertIsNone(self.supervisor.pending)
        self.assertIsNone(self.supervisor.note_prompt)
        self.assertEqual(self.infer_calls, [])

    async def test_cancel_proposal_leaves_no_note(self):
        number, token, _ = await self.request_local_note("discard me")
        filename = json.loads(self.store.task(number)["plan"])["file"]
        await self.supervisor.dispatch("cancel-proposal", token)
        self.assertEqual(self.store.task(number)["status"], "cancelled")
        self.assertFalse((self.workspace / filename).exists())
        await self.supervisor.approve(token)
        self.assertFalse((self.workspace / filename).exists())

    async def test_history_returns_saved_task(self):
        number, token, _ = await self.request_local_note("history marker")
        await self.approve(token)
        await self.supervisor.request("show task history")
        row = self.store.task(number)
        self.assertEqual(row["status"], "completed")
        self.assertIn(f"Task {number}", self.events[-1]["details"])
        self.assertIn("history marker", self.events[-1]["details"])

    async def test_history_renders_saved_greeting_once_and_keeps_distinct_steps(self):
        await self.supervisor.request("hi nori")
        row = self.store.task(1)
        greeting = row["result"]
        self.assertTrue(greeting)
        self.assertEqual(row["details"], greeting)
        self.store.event(1, "Nori", "Distinct event.")
        await self.supervisor.dispatch("seen", "1")
        await self.supervisor.close()
        self.reopen()

        await self.supervisor.request("what happened to task 1")

        details = self.events[-1]["details"]
        self.assertEqual(details, f"Task 1 · {row['provider']} · answered\nhi nori\n{greeting}\nNori · Distinct event.")
        self.assertEqual(self.store.describe(1), details)
        self.assertEqual(self.infer_calls, [])

    async def test_history_clarifies_and_resolves_spoken_task_numbers(self):
        for content in ("grocery list", "grocery budget"):
            _, token, _ = await self.request_local_note(content)
            await self.approve(token)
        await self.supervisor.request("What happened to the grocery tasks?")
        self.assertIn("Which task", self.events[-1]["text"])
        await self.supervisor.request("one")
        self.assertRegex(self.events[-1]["text"], r"Task 1, .* completed")
        await self.supervisor.request("What happened to task two?")
        self.assertRegex(self.events[-1]["text"], r"Task 2, .* completed")
        await self.supervisor.request("What happened to the grocery tasks?")
        self.assertEqual(set(self.supervisor.history_choices), {"1", "2"})
        self.assertEqual(self.infer_calls, [])

    async def test_voice_status_names_paused_work_and_says_when_nothing_is_running(self):
        now = time.time()
        with patch("nori.store.time.time", return_value=now - 17 * 3600):
            self.store.new("run project tests", "codex", {}, "paused",
                           result="Emergency stop. Check the recorded changes. Verification may be incomplete.")
        for request in ("What tasks have you got running right now", "How many tasks do you have right now",
                        "How many tasks have you got"):
            await self.supervisor.request(request, source="voice")
            self.assertEqual(self.events[-1]["text"],
                             "No tasks are running. Task 1, “run project tests,” paused for 17 hours after emergency stop.")
            self.assertIn("Check the recorded changes", self.events[-1]["details"])

        running = self.store.new("review totals.py", "codex", {}, "running")
        await self.supervisor.request("Are you working on anything at the moment", source="voice")
        self.assertTrue(self.events[-1]["text"].startswith(f"Task {running}, “review totals.py,” running"))
        self.assertIn("paused", self.events[-1]["text"])

        self.store.finish(1, "cancelled", "Cancelled.")
        self.store.finish(running, "completed", "Reviewed.")
        await self.supervisor.request("What tasks have you got running right now", source="voice")
        self.assertEqual(self.events[-1]["text"], "No tasks are running.")
        self.assertEqual(self.infer_calls, [])

    async def test_voice_history_recognizes_task_seventeen_and_compound_numbers(self):
        for _ in range(16):
            self.store.new("filler", "codex", {}, "completed")
        number = self.store.new("run project tests", "codex", {}, "paused", result="Emergency stop.")
        self.assertEqual(number, 17)
        await self.supervisor.request("What was Task seventeen alone?", source="voice")
        self.assertIn("Task 17, “run project tests,” paused", self.events[-1]["text"])
        self.assertEqual(json.loads(self.store.task(18)["plan"])["kind"], "history")
        self.assertEqual(self.infer_calls, [])
        for spoken, expected in (("twenty one", 21), ("forty-seven", 47), ("one hundred and six", 106)):
            with self.subTest(spoken=spoken):
                self.assertEqual(intents.task_reference("What was job " + spoken + "?"), expected)
                self.assertEqual(intents.local("cancel task " + spoken)["number"], expected)
                self.assertEqual(intents.local("switch task " + spoken + " to claude")["number"], expected)

    async def test_voice_read_follow_up_uses_listed_file_without_putting_contents_in_context(self):
        (self.workspace / "note-47.txt").write_text("body that should stay out of the next model prompt")
        async def interpret_list(*_):
            return '{"kind":"list"}', 5, "fixture"

        self.infer_impl = interpret_list
        await self.supervisor.request("Yet just tell me whatever you have in the Nori workspace", source="voice")
        await self.approve(self.supervisor.pending[1])
        self.infer_impl = None
        for request in ("What does it say inside that text file",
                        "You said you had a text file forty seven or something in your workspace? What does it say inside?"):
            await self.supervisor.request(request, source="voice")
            number, token, _ = self.supervisor.pending
            self.assertIn("Read note-47.txt", self.events[-1]["text"])
            self.assertEqual(self.store.task(number)["result"], "")
            await self.approve(token)
            self.assertIn("body that should stay", self.store.task(number)["result"])
        self.assertEqual(len(self.infer_calls), 1)
        await self.supervisor.request("Let's talk about something else.")
        prompt = self.infer_calls[-1][1]
        self.assertIn("I found 1 visible project text files. note-47.txt", prompt)
        self.assertIn("Read note-47.txt.", prompt)
        self.assertNotIn("body that should stay", prompt)

    async def test_voice_misheard_filename_resolves_only_one_safe_match(self):
        (self.workspace / "note-47.txt").write_text("approved note contents")
        for request in ("Can you read that noteash forty seven. txt", "Read note dash forty-seven dot txt",
                        "Read note-47. txt"):
            await self.supervisor.request(request, source="voice")
            number, token, _ = self.supervisor.pending
            self.assertIn("Read note-47.txt", self.events[-1]["text"])
            await self.approve(token)
            self.assertEqual(self.store.task(number)["result"], "From note-47.txt: approved note contents")

        (self.workspace / "note 47.txt").write_text("second note")
        await self.supervisor.request("Can you read that noteash forty seven. txt", source="voice")
        self.assertIsNone(self.supervisor.pending)
        self.assertIn("Which file", self.events[-1]["text"])
        self.assertIn("note-47.txt", self.events[-1]["text"])
        self.assertIn("note 47.txt", self.events[-1]["text"])

        outside = self.base / "outside-47.txt"
        outside.write_text("outside workspace contents")
        (self.workspace / "outside-47.txt").symlink_to(outside)
        for request in ("read outside forty seven. txt", f'read "{outside}"', "read ../outside-47.txt"):
            await self.supervisor.request(request, source="voice")
            self.assertIsNone(self.supervisor.pending)
            self.assertNotIn("outside workspace contents", self.events[-1]["text"])
        await self.supervisor.request("read outside-47.txt", source="voice")
        number, token, _ = self.supervisor.pending
        await self.approve(token)
        self.assertEqual(self.store.task(number)["status"], "blocked")
        self.assertNotIn("outside workspace contents", self.store.task(number)["result"])
        self.assertEqual(self.infer_calls, [])

    async def test_cancel_blocked_tasks_preserves_evidence_and_rejects_changed_selection(self):
        task = self.store.new("run project tests", "codex", {})
        self.store.finish(task, "blocked", "Tests failed.", "original report")
        other = self.store.new("edit totals.py", "codex", {}, "running")
        with self.store.db:
            self.store.db.execute("INSERT INTO changes VALUES(?,?,?,?,?,?)",
                                  (task, "totals.py", b"before", 0o600, "after", 0))
        with self.assertRaisesRegex(ValueError, "No tasks were cancelled"):
            self.store.cancel_blocked_tasks([task, other])
        self.assertEqual(self.store.task(task)["status"], "blocked")
        self.store.cancel_blocked_tasks([task])
        row = self.store.task(task)
        self.assertEqual((row["status"], row["result"], row["details"]),
                         ("cancelled", "Tests failed.", "original report"))
        self.assertEqual(self.store.task(other)["status"], "running")
        change = self.store.db.execute("SELECT original,restored FROM changes WHERE task=?", (task,)).fetchone()
        self.assertEqual(tuple(change), (b"before", 0))
        self.assertIn("Prior results and changes retained", self.store.describe(task))

    async def test_undo_preserves_a_concurrent_user_edit(self):
        number, token, _ = await self.request_local_note("original")
        filename = json.loads(self.store.task(number)["plan"])["file"]
        await self.approve(token)
        path = self.workspace / filename
        path.write_text("user changed this after the note was saved\n")

        await self.supervisor.request(f"undo task {number}")
        undo_number, undo_token, _ = self.supervisor.pending
        await self.approve(undo_token)
        self.assertEqual(path.read_text(), "user changed this after the note was saved\n")
        self.assertEqual(self.store.task(number)["status"], "completed")
        self.assertEqual(self.store.task(undo_number)["status"], "blocked")
        self.assertIn("edited later", self.store.task(undo_number)["result"])

    async def test_specialist_handoff_and_pause_stop_the_injected_worker(self):
        source = self.workspace / "app.py"
        source.write_text("print('hello')\n")
        waiting = asyncio.Event()

        async def blocked_inference(provider, instruction, strong, max_output):
            waiting.set()
            await asyncio.Event().wait()

        self.infer_impl = blocked_inference
        await self.supervisor.request("fix app.py")
        number, token, _ = self.supervisor.pending
        await self.supervisor.approve(token)
        await asyncio.wait_for(waiting.wait(), timeout=2)
        self.assertTrue(any(event["phase"] == "handoff" for event in self.events))
        await self.supervisor.pause(number)
        self.assertEqual(self.store.task(number)["status"], "paused")
        self.assertIsNone(self.supervisor.work_id)
        self.assertEqual(source.read_text(), "print('hello')\n")
        self.assertEqual(self.voice.calls, [])

    async def test_approved_backend_switch_returns_one_report_to_the_original_context(self):
        self.supervisor.set_provider("codex")
        source = self.workspace / "app.py"
        source.write_text("VALUE = 1\n")
        started = asyncio.Event()
        settle_codex = asyncio.Event()
        started_claude = asyncio.Event()
        settle_claude = asyncio.Event()

        async def infer(provider, instruction, strong, max_output):
            if not strong:
                return '{"kind":"chat","reply":"Sure."}', 20, "fixture"
            if provider == "codex":
                started.set()
                await settle_codex.wait()
                return '{"edits":{"app.py":"VALUE = 99\\n"}}', 42, "codex fixture"
            self.assertEqual(provider, "claude")
            started_claude.set()
            await settle_claude.wait()
            return '{"edits":{"app.py":"VALUE = 2\\n"}}', 61, "claude fixture"

        self.infer_impl = infer
        await self.supervisor.request("Explain blue moons.")
        origin = self.supervisor.context_id
        await self.supervisor.dispatch("seen", "1")
        await self.supervisor.request("fix app.py")
        number, token, _ = self.supervisor.pending
        await self.supervisor.approve(token)
        worker = self.supervisor.worker
        await asyncio.wait_for(started.wait(), 3)

        await self.supervisor.request(f"switch task {number} to Claude Code")
        self.assertIsNotNone(self.supervisor.pending)
        approval, switch_token, _ = self.supervisor.pending
        await self.supervisor.approve(switch_token)
        await self.supervisor.approve(switch_token)
        await self.supervisor.approve(token)
        self.assertIs(self.supervisor.worker, worker)
        self.assertFalse(started_claude.is_set())
        self.assertEqual(self.store.model_calls(number), 1)

        settle_codex.set()
        await asyncio.wait_for(started_claude.wait(), 3)
        self.assertEqual(source.read_text(), "VALUE = 1\n")
        await self.supervisor.request("ask OpenCode to explain shooting stars")
        self.assertNotEqual(self.supervisor.context_id, origin)
        await self.supervisor.dispatch("seen", str(approval + 1))
        settle_claude.set()
        await asyncio.wait_for(worker, 3)

        row = self.store.task(number)
        self.assertEqual((row["status"], row["attempts"]), ("completed", 1))
        self.assertEqual([row[0] for row in self.store.db.execute("SELECT id FROM tasks WHERE attempts>0")], [number])
        self.assertEqual(source.read_text(), "VALUE = 2\n")
        self.assertEqual(self.supervisor.provider, "codex")
        self.assertEqual([call[0] for call in self.infer_calls if call[2]], ["codex", "claude"])
        reports = [event for event in self.events if event["receipt"] == str(number)]
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["context_id"], origin)
        self.assertIn("Verified written contents", reports[0]["text"])
        self.assertFalse(any(event["receipt"] == str(approval) for event in self.events))
        report = json.loads((self.state / "reports" / f"task-{number:06d}" / "report.json").read_text())
        self.assertEqual(report["context_id"], origin)
        self.assertEqual([(call["provider"], call["actual"]) for call in report["model_calls"]],
                         [("codex", 42), ("claude", 61)])
        self.assertEqual(sum(use["tool"] == "task.report" for use in report["tools"]), 1)
        await self.supervisor.dispatch("seen", str(number))
        await self.supervisor.close()
        self.reopen()
        self.assertEqual(self.events, [])
        self.assertEqual([call[0] for call in self.infer_calls if call[2]], ["codex", "claude"])

    async def test_backend_switch_to_approved_fallback_keeps_both_reservations_on_the_task(self):
        self.supervisor.set_provider("codex")
        source = self.workspace / "app.py"
        for failure, tokens in [("Provider is rate limited.", None), ("Worker could not start.", 0)]:
            with self.subTest(failure=failure):
                source.write_text("VALUE = 1\n")
                before = len(self.infer_calls)
                remaining = self.store.remaining_windows()

                async def infer(provider, instruction, strong, max_output):
                    self.assertTrue(strong)
                    if provider == "codex":
                        raise providers.ProviderError(failure, tokens)
                    self.assertEqual(provider, "opencode")
                    return '{"edits":{"app.py":"VALUE = 2\\n"}}', 27, "opencode fixture"

                self.infer_impl = infer
                await self.supervisor.request("fix app.py; fallback to OpenCode")
                number, token, _ = self.supervisor.pending
                self.assertIn("Allow opencode to receive the same files", self.events[-1]["details"])
                self.assertEqual(len(self.infer_calls), before)
                await self.approve(token)
                await self.approve(token)

                row = self.store.task(number)
                self.assertEqual((row["status"], row["attempts"]), ("completed", 1))
                self.assertEqual(source.read_text(), "VALUE = 2\n")
                self.assertEqual([call[0] for call in self.infer_calls[before:]], ["codex", "opencode"])
                usage = self.store.db.execute(
                    "SELECT provider,reserved,actual FROM budget WHERE task=? ORDER BY id", (number,)
                ).fetchall()
                self.assertEqual([(call["provider"], call["actual"]) for call in usage],
                                 [("codex", tokens), ("opencode", 27)])
                charged = (usage[0]["reserved"] if tokens is None else tokens) + 27
                self.assertEqual(self.store.remaining_windows(), tuple(window - charged for window in remaining))
                reports = [event for event in self.events if event["receipt"] == str(number)]
                self.assertEqual(len(reports), 1)
                self.assertEqual(reports[0]["context_id"], json.loads(row["plan"])["context_id"])
                await self.supervisor.dispatch("seen", str(number))

    async def test_backend_switch_does_not_retry_an_uncertain_call_or_bypass_the_task_cap(self):
        self.supervisor.set_provider("codex")
        source = self.workspace / "app.py"
        source.write_text("VALUE = 1\n")
        for may_be_running in (True, False):
            with self.subTest(may_be_running=may_be_running):
                before = len(self.infer_calls)
                self.store.set("task_cap", 6000)

                async def infer(provider, instruction, strong, max_output):
                    self.assertEqual(provider, "codex")
                    raise providers.ProviderError("No provider result.", may_be_running=may_be_running)

                self.infer_impl = infer
                await self.supervisor.request("fix app.py; fallback to Claude Code")
                number, token, _ = self.supervisor.pending
                await self.approve(token)
                row = self.store.task(number)
                self.assertEqual((row["status"], row["attempts"]), ("blocked", 1))
                reason = "No provider result." if may_be_running else "This task reached its model-call or token limit."
                self.assertEqual(row["result"], reason)
                self.assertEqual([call[0] for call in self.infer_calls[before:]], ["codex"])
                self.assertEqual(self.store.model_calls(number), 1)
                self.assertEqual(source.read_text(), "VALUE = 1\n")
                await self.supervisor.dispatch("seen", str(number))

    async def start_native_specialist(self):
        self.supervisor.set_provider("codex")
        (self.workspace / "app.py").write_text("VALUE = 1\n")
        self.infer_impl = providers.infer
        await self.supervisor.request("fix app.py")
        number, token, _ = self.supervisor.pending
        await self.supervisor.approve(token)
        return number, token, self.supervisor.worker

    async def assert_specialist_failure(self, number, token, message, actuals):
        await self.supervisor.approve(token)
        self.supervisor.deliver_saved()
        row = self.store.task(number)
        self.assertEqual((row["status"], row["attempts"]), ("blocked", 1))
        self.assertIsNone(self.supervisor.work_id)
        self.assertIsNone(self.supervisor.worker)
        self.assertEqual(len(self.infer_calls), len(actuals))
        self.assertTrue(all(call[2] for call in self.infer_calls))
        self.assertEqual((self.workspace / "app.py").read_text(), "VALUE = 1\n")

        paths = list(self.state.glob("reports/*/report.json"))
        self.assertEqual(len(paths), 1)
        report = json.loads(paths[0].read_text())
        self.assertEqual((report["task"], report["status"]), (number, "blocked"))
        self.assertEqual(report["changes"], [])
        self.assertIn(message, report["outcome"])
        self.assertEqual(sum(tool["tool"] == "task.report" for tool in report["tools"]), 1)
        calls = report["model_calls"]
        self.assertEqual([call["actual"] for call in calls], actuals)
        self.assertTrue(all(call["reserved"] > 0 for call in calls))
        reserved = sum(call["reserved"] for call in calls if call["actual"] is None)
        self.assertIn(f"+ {reserved:,} reserved /", self.store.usage())

        delivered = [event for event in self.events if event["receipt"]]
        self.assertEqual([event["receipt"] for event in delivered], [str(number)])
        self.assertIn(message, delivered[0]["text"])
        await self.supervisor.dispatch("seen", str(number))
        await self.supervisor.close()
        self.reopen()
        self.supervisor.deliver_saved()
        self.assertEqual(self.events, [])
        self.assertIsNone(self.supervisor.work_id)
        self.assertEqual(len(self.infer_calls), len(actuals))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)
        row = self.store.task(number)
        self.assertEqual((row["status"], row["attempts"], row["reported"]), ("blocked", 1, 1))
        self.assertEqual(json.loads(paths[0].read_text()), report)

    async def test_hung_specialist_times_out_and_stops_worker_and_child(self):
        connected = asyncio.get_running_loop().create_future()

        def accept(reader, writer):
            connected.set_result((reader, writer))

        child = textwrap.dedent('''
            import os, socket, sys
            with socket.create_connection(('127.0.0.1', int(sys.argv[1]))) as sock:
                sock.sendall(f'{os.getppid()} {os.getpid()}\\n'.encode())
                sock.recv(1)
        ''')
        parent = "import subprocess, sys; subprocess.run([sys.executable, '-c', *sys.argv[1:]], check=True)"
        async with await asyncio.start_server(accept, '127.0.0.1', 0) as server:
            port = server.sockets[0].getsockname()[1]
            command = ([sys.executable, '-c', parent, child, str(port)], {})
            with (patch.object(providers, '_native_command', return_value=command) as launch,
                  patch.object(providers, '_NATIVE_TIMEOUT_SECONDS', 1.5)):
                number, token, worker = await self.start_native_specialist()
                reader, writer = await asyncio.wait_for(connected, 4)
                try:
                    parent_pid, child_pid = map(int, (await asyncio.wait_for(reader.readline(), 2)).split())
                    self.assertTrue(Path(f'/proc/{parent_pid}').is_dir())
                    self.assertTrue(Path(f'/proc/{child_pid}').is_dir())
                    self.assertEqual(self.store.task(number)["status"], "running")
                    await asyncio.wait_for(asyncio.shield(worker), 4)
                    self.assertFalse(Path(f'/proc/{parent_pid}').exists())
                    self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
                finally:
                    writer.close()
                    await writer.wait_closed()
                await self.assert_specialist_failure(number, token, "worker timed out", [0])
                launch.assert_called_once()

    async def test_specialist_exit_without_callback_releases_unused_budget(self):
        command = ([sys.executable, '-c', 'raise SystemExit(0)'], {})
        with patch.object(providers, '_native_command', return_value=command) as launch:
            number, token, worker = await self.start_native_specialist()
            await asyncio.wait_for(asyncio.shield(worker), 4)
            await self.assert_specialist_failure(number, token, "exited (status 0) before returning a result", [0])
            launch.assert_called_once()

    async def test_specialist_death_after_request_keeps_unknown_usage_without_retry(self):
        # The CLI gets a transport response, then dies before Nori receives a result.
        program = textwrap.dedent('''
            from http.client import HTTPConnection
            import os, signal, sys
            from urllib.parse import urlsplit
            endpoint = urlsplit(sys.argv[1])
            connection = HTTPConnection(endpoint.hostname, endpoint.port, timeout=3)
            connection.request('POST', endpoint.path + '/responses', b'{}', {'Authorization': 'Bearer fixture'})
            assert connection.getresponse().read() == b'accepted'
            os.kill(os.getpid(), signal.SIGTERM)
        ''')

        def command(_provider, _model, endpoint, *_):
            return [sys.executable, '-c', program, endpoint], {}

        def lose_result(_headers, _body, _model, _prompt, _limit, cancelled, relay):
            relay(b'accepted')
            cancelled.wait(4)
            return json.dumps({"edits": {"app.py": "VALUE = 2\n"}}), 42, "late fixture"

        with (patch.object(providers, '_native_command', side_effect=command) as launch,
              patch.object(providers, '_codex_call', side_effect=lose_result) as upstream):
            number, token, worker = await self.start_native_specialist()
            await asyncio.wait_for(asyncio.shield(worker), 4)
            await self.assert_specialist_failure(number, token, "exited (signal 15) before returning a result", [None])
            self.assertIn("Provider usage is unknown", self.store.task(number)["result"])
            launch.assert_called_once()
            upstream.assert_called_once()

    async def test_provider_quota_exhaustion_mid_task_leaves_one_report(self):
        evidence_request = json.dumps({"question": "What did the app.py checks find?"})
        stream = {"type": "response.completed", "response": {
            "usage": {"total_tokens": 42, "output_tokens": 12},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": evidence_request}]}],
        }}
        available = Mock(status=200)
        available.read.return_value = b"data: " + json.dumps(stream).encode() + b"\n"
        exhausted = Mock(status=429)
        connection = Mock()
        connection.getresponse.side_effect = [available, exhausted]

        async def infer(_provider, prompt, _strong, limit):
            model = "fixture"
            original = {"model": model, "stream": True, "input": [
                {"type": "message", "role": role, "content": [{"type": "input_text", "text": body}]}
                for role, body in [("developer", providers._SYSTEM), ("user", prompt)]
            ]}
            return providers._codex_call({}, original, model, prompt, limit)

        allowance = ({"5-hour": 50, "Weekly": 25}, {
            "rate_limit": {"allowed": True}, "credits": {"has_credits": False},
        })
        with (patch.object(providers, "_codex_usage", return_value=allowance),
              patch.object(providers.http.client, "HTTPSConnection", return_value=connection)):
            (self.workspace / "app.py").write_text("VALUE = 1\n")
            self.infer_impl = infer
            await self.supervisor.request("fix app.py")
            number, token, _ = self.supervisor.pending
            await self.approve(token)
            await self.assert_specialist_failure(number, token, "The provider is rate limited.", [42, None])
        self.assertEqual(connection.request.call_count, 2)
        self.assertTrue(all(call.args[0] == "POST" for call in connection.request.call_args_list))
        self.assertIn("Prior records (data):", self.infer_calls[1][1])

    async def test_specialist_loop_on_same_tool_output_stops_with_one_report(self):
        evidence = ["Task 12 · completed. Verifier reported a failing app.py test."]
        question = "What did the app.py checks find?"

        async def repeating_worker(_provider, prompt, _strong, _limit):
            if len(self.infer_calls) > 1:
                self.assertTrue(prompt.endswith(json.dumps(evidence)))
            return json.dumps({"question": question}), 42, "looping fixture"

        (self.workspace / "app.py").write_text("VALUE = 1\n")
        self.infer_impl = repeating_worker
        await self.supervisor.request("fix app.py")
        number, token, _ = self.supervisor.pending
        with patch.object(self.store, "prior_checks", return_value=evidence) as prior_checks:
            await self.approve(token)
            await self.assert_specialist_failure(number, token, "The specialist kept requesting the same tool output.", [42, 42])
            prior_checks.assert_called_once_with(question, str(self.workspace), number)

    async def test_audio_loss_during_conversation_preserves_one_reply_and_starts_no_run(self):
        class AudioProcess:
            def __init__(self):
                self.returncode = None
                self.exited = asyncio.Event()

            def exit(self, code):
                self.returncode = code
                self.exited.set()

            def terminate(self):
                self.exit(-signal.SIGTERM)

            async def wait(self):
                await self.exited.wait()
                return self.returncode

            async def communicate(self):
                await self.wait()
                return None, b""

        recorder, player = AudioProcess(), AudioProcess()
        recorders = iter([AudioProcess(), recorder])
        playback_started = asyncio.Event()
        audio_dir = self.base / "audio"

        async def spawn(command, *args, **_kwargs):
            path = Path(args[-1])
            if command == "pw-record":
                with wave.open(str(path), "wb") as wav:
                    wav.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
                    wav.writeframes(b"\x00\x00" * 200)
                return next(recorders)
            self.assertEqual(command, "pw-play")
            self.assertTrue(path.name.startswith("nori-tts-"))
            playback_started.set()
            return player

        with (patch("nori.voice.RUNTIME_DIR", audio_dir),
              patch("nori.voice.asyncio.create_subprocess_exec", spawn)):
            voice = self.supervisor.voice = self.voice = Voice()
            self.store.set("muted", False)
            with (patch.object(voice, "_synthesize", return_value=(np.zeros(200, dtype=np.int16), 16_000)),
                  patch.object(voice, "_play_ding", return_value=None),
                  patch.object(voice, "_transcribe", return_value=("What is a blue moon?", True)) as transcribe):
                await self.supervisor.dispatch("press")
                await self.supervisor.dispatch("release")
                conversation = self.supervisor.foreground
                await asyncio.wait_for(playback_started.wait(), 2)
                player.exit(1)
                await asyncio.wait_for(self.supervisor.speech, 2)

                await self.supervisor.dispatch("seen", "1")
                await self.supervisor.dispatch("press")
                recorder.exit(1)
                with self.assertLogs("nori.supervisor", level="WARNING") as capture_log:
                    await self.supervisor.dispatch("release")
                self.assertIn("exited with status 1", capture_log.output[0])
                await self.supervisor.dispatch("release")
                transcribe.assert_called_once()
                self.assertIs(self.supervisor.foreground, conversation)

        failures = self.store.db.execute("SELECT message FROM events WHERE agent='Speech'").fetchall()
        self.assertEqual([row["message"] for row in failures], ["Playback failed (OSError)."])
        delivered = [event for event in self.events if event["receipt"]]
        self.assertEqual([event["receipt"] for event in delivered], ["1"])
        self.assertIn("A blue moon is the second full moon", delivered[0]["text"])
        mic_notices = [event for event in self.events if "Microphone input stopped" in event["text"]]
        self.assertEqual(len(mic_notices), 1)
        self.assertIn("type in Nori’s panel", mic_notices[0]["text"])
        self.assertEqual(list(audio_dir.iterdir()), [])
        paths = list(self.state.glob("reports/*/report.json"))
        self.assertEqual(len(paths), 1)
        report = json.loads(paths[0].read_text())
        self.assertIn("A blue moon is the second full moon", report["outcome"])
        self.assertEqual(sum(tool["tool"] == "task.report" for tool in report["tools"]), 1)
        await self.supervisor.close()
        self.reopen()
        self.assertEqual(self.events, [])
        self.assertEqual(len(self.infer_calls), 1)
        self.assertIsNone(self.supervisor.work_id)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)
        row = self.store.task(1)
        self.assertEqual((row["status"], row["attempts"], row["reported"]), ("answered", 0, 1))

    async def test_unknown_usage_remains_reserved_and_cap_blocks_before_inference(self):
        await self.supervisor.request("What is a blue moon?")
        self.assertEqual(len(self.infer_calls), 1)
        usage = self.store.usage()
        self.assertIn("0 measured +", usage)
        self.assertIn("reserved /", usage)

        self.store.set("task_cap", 1)
        calls = len(self.infer_calls)
        await self.supervisor.request("Explain why the sky is blue.")
        self.assertEqual(len(self.infer_calls), calls)
        self.assertEqual(self.store.task(2)["status"], "blocked")

    async def test_provider_usage_above_reservation_is_counted_and_blocks_edits(self):
        async def over_budget(*_):
            return json.dumps({"edits": {"new.txt": "some content"}}), 9000, "fake"

        self.infer_impl = over_budget
        await self.supervisor.request("create new.txt")
        number, token, _ = self.supervisor.pending
        await self.approve(token)
        self.assertEqual(self.store.task(number)["status"], "blocked")
        self.assertIn("more tokens than Nori reserved", self.store.task(number)["result"])
        self.assertIn("9,000 measured", self.store.usage())
        self.assertFalse((self.workspace / "new.txt").exists())

    async def test_restart_recovery_cancels_proposals_and_pauses_uncertain_work(self):
        proposed = self.store.new("create a note saying proposed", "codex", {}, "proposed")
        self.store.task(proposed)  # Keep a row id for assertions.
        interrupted = self.store.new("fix app.py", "codex", {"kind": "edit"}, "running")
        self.store.set("unused", True)
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET deadline=? WHERE id=?", (time.time() + 60, interrupted))

        self.supervisor.recover()
        self.assertEqual(self.store.task(proposed)["status"], "cancelled")
        self.assertEqual(self.store.task(interrupted)["status"], "paused")
        self.assertIsNone(self.supervisor.work_id)
        self.assertEqual(self.infer_calls, [])

    async def test_recovery_resumes_safe_local_read_without_provider_or_audio(self):
        (self.workspace / "hello.txt").write_text("readable")
        plan = {"kind": "list", "root": str(self.workspace), "provider": "codex"}
        number = self.store.new("list project files", "codex", plan, "approved")
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET deadline=? WHERE id=?", (time.time() + 60, number))

        self.supervisor.recover()
        await asyncio.sleep(0.05)
        if self.supervisor.worker:
            await self.supervisor.worker
        self.assertEqual(self.store.task(number)["status"], "completed")
        self.assertEqual(self.infer_calls, [])
        await asyncio.sleep(0)
        # Delivery uses the injected fake voice only; no real audio device exists here.
        self.assertTrue(all(call[0] == "speak" for call in self.voice.calls))

    async def test_context_contains_five_size_capped_recent_conversation_pairs(self):
        await self.supervisor.request("What is a blue moon?")
        for index in range(5):
            await self.supervisor.request(f"Question {index}: "+("why " * 100))
        self.assertEqual(len(self.supervisor.short_context), 5)
        self.assertTrue(self.supervisor.short_context[0][0].startswith("Question 0"))
        recent = json.loads(self.infer_calls[-1][1].split("\n",1)[1])["recent"]
        self.assertEqual(len(recent), 5)
        self.assertEqual(recent[0][0], "What is a blue moon?")
        self.assertTrue(all(len(request) <= 160 and len(reply) <= 150 for request,reply in recent))
        self.assertEqual(self.voice.calls, [])

    async def test_rollover_and_restart_preserve_cancelled_work_and_its_receipt(self):
        file = self.workspace / "app.py"
        file.write_text("VALUE = 1\n")
        verifying = asyncio.Event()

        async def checks(_):
            if file.read_text() == "VALUE = 1\n":
                return True, VALUE_TEST_SUCCESS
            verifying.set()
            await asyncio.Future()

        async def reply(provider, instruction, strong, max_output):
            result = {"edits": {"app.py": "VALUE = 2\n"}} if strong else {"kind": "chat", "reply": "Sure."}
            return json.dumps(result), 80, "fixture"

        self.infer_impl = reply
        self.store.set("rollover", 50000)
        await self.supervisor.request("Please explain a blue moon.")
        before = self.supervisor.context_id
        await self.supervisor.dispatch("seen", "1")

        with patch("nori.supervisor.run_checks", checks):
            await self.supervisor.request("fix app.py and run tests")
            number, token, _ = self.supervisor.pending
            await self.supervisor.approve(token)
            await asyncio.wait_for(verifying.wait(), timeout=3)
            worker = self.supervisor.worker
            reservation = dict(self.store.db.execute("SELECT * FROM budget WHERE task=?", (number,)).fetchone())
            self.supervisor.context_tokens = 49_900
            await self.supervisor.request("Explain shooting stars.")
            self.assertNotEqual(self.supervisor.context_id, before)
            self.assertNotIn("blue moon", self.infer_calls[-1][1])
            self.assertIs(self.supervisor.worker, worker)
            await self.supervisor.dispatch("seen", str(number+1))
            await self.supervisor.request(f"cancel task {number}")
            control, cancel_token, _ = self.supervisor.pending
            self.assertEqual(self.store.task(number)["status"], "running")
            await self.supervisor.approve(cancel_token)
            await self.supervisor.approve(cancel_token)

        row = self.store.task(number)
        self.assertEqual((row["status"], row["attempts"], row["reported"]), ("cancelled", 1, 0))
        self.assertTrue(worker.cancelled())
        self.assertEqual(self.store.task(control)["reported"], 1)
        self.assertEqual(self.events[-1]["receipt"], str(number))
        self.assertEqual(file.read_text(), "VALUE = 2\n")

        await self.supervisor.close()
        infer, quota = self.supervisor.infer, self.supervisor.quota
        self.store.db.close()
        self.store = Store(self.state)
        self.supervisor = Supervisor(self.store, self.events.append, self.voice, infer, quota)
        self.events.clear()
        self.supervisor.recover()
        self.supervisor.deliver_saved()
        self.assertEqual([event["receipt"] for event in self.events], [str(number)])
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM budget WHERE task=?", (number,)).fetchone()), reservation)
        self.assertEqual(sum(call[2] for call in self.infer_calls), 1)
        await self.supervisor.dispatch("seen", str(number))
        self.supervisor.deliver_saved()
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.store.task(number)["reported"], 1)
        await self.supervisor.request(f"What happened to the cancelled tests on {date.today()}?")
        self.assertRegex(self.events[-1]["text"], rf"Task {number}, .* cancelled")

    async def test_specialist_gets_scoped_test_evidence_without_leaking_history_to_chat(self):
        (self.workspace / "app.py").write_text("VALUE = 1\n")
        for project, evidence in ((self.workspace, "Fixture tests passed"), (self.base, "Outside tests passed")):
            number = self.store.new("run fixture tests", "codex", {"kind": "check", "root": str(project)})
            self.store.event(number, "Verifier", evidence)
            self.store.finish(number, "completed", "The Python test suite passed.", "private details")

        async def reply(provider, instruction, strong, max_output):
            if not strong:
                result = {"kind": "chat", "reply": "Sure."}
            elif "Prior records" in instruction:
                result = {"result": "Reviewed the fixture."}
            else:
                result = {"question": "Which fixture tests passed?"}
            return json.dumps(result), 80, "fixture"

        self.infer_impl = reply
        await self.supervisor.request("review app.py")
        await self.approve(self.supervisor.pending[1])
        prompt = self.infer_calls[-1][1]
        self.assertIn("Fixture tests passed", prompt)
        self.assertNotIn("Outside tests", prompt)
        self.assertNotIn("private details", prompt)
        await self.supervisor.request("What happened to task 1 today?")
        self.assertRegex(self.events[-1]["text"], r"Task 1, .* completed")
        with patch.object(self.store, "history", side_effect=AssertionError("unrequested history lookup")):
            await self.supervisor.request("Tell me about clouds.")
        self.assertEqual(self.store.task(5)["status"], "answered")
        prompt = self.infer_calls[-1][1]
        self.assertIn("Task 1, “run fixture tests,” completed", prompt)
        self.assertNotIn("private details", prompt)
        self.assertNotIn("Outside tests", prompt)
        self.assertNotIn("suite passed", prompt)

    async def test_versioned_catalog_is_shared_and_records_scoped_redacted_evidence(self):
        path=self.workspace/"app.py"
        async def edits(*_):
            return json.dumps({"edits":{"app.py":"VALUE = 2\n"}}), 80, "fixture"

        self.infer_impl=edits
        matches=catalog.search("run Python unit tests")
        self.assertLessEqual(len(matches),3)
        self.assertEqual(matches[0]["id"],"project.check")
        self.assertNotIn("inputs",matches[0])
        self.assertEqual(catalog.select(matches[0]["id"])["timeout_seconds"],22)
        with self.assertRaisesRegex(ValueError,"version is unavailable"):
            catalog.pin({"catalog_version":"2.0.0"})
        await self.supervisor.request("list tools")
        self.assertIn(catalog.VERSION,self.supervisor.detail)
        self.assertEqual(self.infer_calls,[])

        for provider in ("codex","claude","opencode"):
            with self.subTest(provider=provider):
                path.write_text("VALUE = 1\n")
                self.supervisor.provider=provider
                await self.supervisor.request("fix tests in app.py")
                number,token,_=self.supervisor.pending
                self.assertEqual(path.read_text(),"VALUE = 1\n")
                self.assertEqual(json.loads(self.store.task(number)["plan"])["catalog_version"],catalog.VERSION)
                with patch("nori.supervisor.run_checks",return_value=(True,"token=secret\n"+"x"*4000)):
                    await self.approve(token)
                self.assertEqual(self.store.task(number)["status"],"completed")
                self.assertEqual(path.read_text(),"VALUE = 2\n")
                actual_provider,prompt,strong,_=self.infer_calls[-1]
                self.assertEqual((actual_provider,strong),(provider,True))
                contract=json.loads(prompt.split("Catalog (local lookup): ",1)[1].split("\n",1)[0])
                self.assertEqual(contract["selected_tool"]["id"],"workspace.checkpoint")
                self.assertTrue(all("inputs" not in match for match in contract["matches"]))
                report=json.loads((self.state/"reports"/f"task-{number:06d}"/"report.json").read_text())
                self.assertEqual((report["task"],report["backend"]),(number,provider))
                self.assertEqual([entry["tool"] for entry in report["tools"]],
                                 ["workspace.checkpoint","project.check","project.check","task.report"])
                for entry in report["tools"]:
                    self.assertTrue(entry["agent_id"].startswith(f"task-{number}/"))
                    self.assertEqual((entry["version"],entry["result_version"]),(catalog.VERSION,1))
                log=(self.state/report["check"]["log"]).read_bytes()
                self.assertEqual(len(log),catalog.CHECK_OUTPUT)
                self.assertTrue(log.startswith(b"token=[redacted]\n"))
                self.assertNotIn("secret",json.dumps(report))

    async def test_tested_edit_keeps_failing_baseline_and_passing_verification(self):
        path = self.workspace / "app.py"
        path.write_text("VALUE = 3\n")
        checked = []

        async def check(workspace):
            checked.append(workspace.read("app.py")[0])
            if checked[-1] == b"VALUE = 3\n":
                return False, VALUE_TEST_FAILURE
            return True, VALUE_TEST_SUCCESS

        async def edit(*_):
            self.assertEqual(checked, [b"VALUE = 3\n"])
            return json.dumps({"edits": {"app.py": "VALUE = 2\n"}}), 80, "fixture"

        self.infer_impl = edit
        with patch("nori.supervisor.run_checks", side_effect=check):
            await self.supervisor.request("fix tests in app.py")
            number, token, _ = self.supervisor.pending
            await self.approve(token)

        self.assertEqual(checked, [b"VALUE = 3\n", b"VALUE = 2\n"])
        report = json.loads((self.state / "reports" / f"task-{number:06d}" / "report.json").read_text())
        self.assertEqual(report["status"], "completed")
        baseline, verification = report["baseline_check"], report["check"]
        self.assertIs(baseline["passed"], False)
        self.assertIs(verification["passed"], True)
        self.assertNotEqual(baseline["log"], verification["log"])
        self.assertEqual((self.state / baseline["log"]).read_text(), VALUE_TEST_FAILURE)
        self.assertEqual((self.state / verification["log"]).read_text(), VALUE_TEST_SUCCESS)

    async def run_tested_edit(self, reply):
        path = self.workspace / "app.py"
        path.write_text("VALUE = 3\n")

        async def check(workspace):
            if workspace.read("app.py")[0] == b"VALUE = 3\n":
                return False, VALUE_TEST_FAILURE
            return True, VALUE_TEST_SUCCESS

        async def edit(provider, prompt, strong, limit):
            return reply, 80, "fixture"

        self.infer_impl = edit
        with patch("nori.supervisor.run_checks", side_effect=check):
            await self.supervisor.request("fix tests in app.py")
            number, token, _ = self.supervisor.pending
            await self.approve(token)
        return number, path

    async def test_first_specialist_prompt_includes_the_failing_baseline_check_output(self):
        number, path = await self.run_tested_edit(json.dumps({"edits": {"app.py": "VALUE = 2\n"}}))
        self.assertEqual(self.store.task(number)["status"], "completed")
        self.assertEqual(len(self.infer_calls), 1)
        prompt = self.infer_calls[0][1]
        self.assertIn(json.dumps({"failing_check_output": VALUE_TEST_FAILURE})[1:-1], prompt)

    async def test_specialist_reply_shapes_with_one_leading_object_complete_the_edit(self):
        edit = json.dumps({"edits": {"app.py": "VALUE = 2\n"}, "result": "Changed the value."})
        shapes = {
            "trailing prose": edit + "\n\nI changed VALUE to 2 so the test passes.",
            "trailing prose with braces": edit + "\nNote: use {curly} braces in {docs}.",
            "fenced": "```json\n" + edit + "\n```",
            "fenced with prose after": "```json\n" + edit + "\n```\nThat should fix it.",
            "prose then fence": "Here is the fix:\n```json\n" + edit + "\n```",
        }
        for name, reply in shapes.items():
            with self.subTest(shape=name):
                self.infer_calls.clear()
                number, path = await self.run_tested_edit(reply)
                self.assertEqual(self.store.task(number)["status"], "completed")
                self.assertEqual(path.read_text(), "VALUE = 2\n")
                self.assertEqual(len(self.infer_calls), 1)

    async def test_specialist_reply_with_two_objects_or_no_object_stops_readably_without_a_rerun(self):
        first = json.dumps({"edits": {"app.py": "VALUE = 2\n"}})
        second = json.dumps({"edits": {"app.py": "VALUE = 5\n"}})
        cases = {
            "two objects": (first + "\n" + second, "more than one JSON result"),
            "object and question": (first + json.dumps({"question": "Which test?"}), "more than one JSON result"),
            "prose only": ("I cannot edit this file.", "did not contain a JSON result"),
            "broken object": ('{"edits": {"app.py": ', "not valid JSON"),
        }
        for name, (reply, message) in cases.items():
            with self.subTest(shape=name):
                self.infer_calls.clear()
                number, path = await self.run_tested_edit(reply)
                row = self.store.task(number)
                self.assertEqual(row["status"], "blocked")
                self.assertIn(message, row["result"])
                self.assertNotIn("Extra data", row["result"])
                self.assertEqual(path.read_text(), "VALUE = 3\n")
                self.assertEqual(len(self.infer_calls), 1)


    async def test_failed_run_tests_proposal_shows_recovery_before_rerun_dispatch(self):
        path = self.workspace / "app.py"
        path.write_text("VALUE = 3\n")

        async def check(workspace):
            if workspace.read("app.py")[0] == b"VALUE = 3\n":
                return False, VALUE_TEST_FAILURE
            return True, VALUE_TEST_SUCCESS

        with patch("nori.supervisor.run_checks", side_effect=check) as checks:
            await self.supervisor.request("run tests")
            first, token, _ = self.supervisor.pending
            await self.approve(token)
            self.assertEqual(self.store.task(first)["status"], "blocked")
            self.assertIn("AssertionError: 3 != 2", self.store.task(first)["result"])

            await self.supervisor.request("run tests")
            rerun, token, _ = self.supervisor.pending
            proposal = self.events[-1]
            self.assertEqual(proposal["phase"], "confirm")
            self.assertIn(f"Tests last failed in task {first}.", proposal["text"])
            self.assertIn("Open that report and fix the failing code or test.", proposal["text"])
            self.assertEqual(self.store.task(rerun)["attempts"], 0)
            self.assertIsNone(self.supervisor.worker)
            checks.assert_awaited_once()
            self.assertEqual(self.infer_calls, [])

            path.write_text("VALUE = 2\n")
            await self.approve(token)
            self.assertEqual(checks.await_count, 2)
            self.assertEqual(self.store.task(rerun)["status"], "completed")
            await self.supervisor.request("run tests")
            self.assertNotIn("last failed", self.events[-1]["text"])

    async def test_unconfirmed_pause_holds_new_writes_and_expiry_leaves_task_paused(self):
        path=self.workspace/"app.py"
        path.write_text("VALUE = 1\n")
        provider_started=asyncio.Event()
        provider_response=asyncio.Event()
        write_held=asyncio.Event()

        async def edit(*_):
            provider_started.set()
            await provider_response.wait()
            return json.dumps({"edits":{"app.py":"VALUE = 2\n"}}), 80, "fixture"

        self.infer_impl=edit
        await self.supervisor.request("fix app.py")
        number,token,_=self.supervisor.pending
        await self.supervisor.approve(token)
        await asyncio.wait_for(provider_started.wait(),3)
        await self.supervisor.request(f"pause task {number}",source="voice")
        pause,_,_=self.supervisor.pending
        self.assertIn("in-flight operation is settling",self.supervisor.detail)
        wait_for_control=self.supervisor.wait_for_control

        async def stalled(number):
            write_held.set()
            await wait_for_control(number)

        with patch.object(self.supervisor,"wait_for_control",side_effect=stalled):
            provider_response.set()
            await asyncio.wait_for(write_held.wait(),2)
        self.assertEqual(path.read_text(),"VALUE = 1\n")
        self.assertEqual(self.store.task(pause)["status"],"proposed")
        _,approval,_=self.supervisor.pending
        self.supervisor.pending=pause,approval,time.monotonic()-1
        await self.supervisor.expire_pending()
        self.assertEqual(self.store.task(number)["status"],"paused")
        self.assertEqual(self.store.task(pause)["status"],"cancelled")
        self.assertEqual(path.read_text(),"VALUE = 1\n")
        await self.supervisor.request(f"continue task {number}")
        await self.approve(self.supervisor.pending[1])
        self.assertEqual(self.store.task(number)["status"],"completed")
        self.assertEqual(path.read_text(),"VALUE = 2\n")
        self.assertEqual(len(self.infer_calls),1)

    async def test_pause_after_write_survives_restart_and_resume_runs_only_pending_check(self):
        path=self.workspace/"app.py"
        path.write_text("VALUE = 1\n")
        verifying=asyncio.Event()

        async def edit(*_):
            return json.dumps({"edits":{"app.py":"VALUE = 2\n"}}), 80, "fixture"

        async def check(_):
            if path.read_text() == "VALUE = 1\n":
                return True, VALUE_TEST_SUCCESS
            verifying.set()
            await asyncio.Event().wait()

        self.infer_impl=edit
        with patch("nori.supervisor.run_checks",side_effect=check):
            await self.supervisor.request("fix tests in app.py")
            number,token,_=self.supervisor.pending
            await self.supervisor.approve(token)
            await asyncio.wait_for(verifying.wait(),3)
            before=path.stat()
            self.assertEqual(path.read_text(),"VALUE = 2\n")
            await self.supervisor.request(f"pause task {number}",source="voice")
            self.assertEqual(self.store.task(number)["status"],"running")
            await self.approve(self.supervisor.pending[1])
        reservation=dict(self.store.db.execute("SELECT * FROM budget WHERE task=?",(number,)).fetchone())
        self.assertEqual(self.store.task(number)["status"],"paused")
        await self.supervisor.close()
        self.reopen()
        self.assertIsNone(self.supervisor.worker)
        self.assertEqual(self.store.task(number)["status"],"paused")
        # A local-only continuation needs neither a model reservation nor an edit.
        self.store.set("task_cap",1)
        with patch("nori.supervisor.run_checks",return_value=(True,"Ran 1 test in 0.001s")) as retry:
            await self.supervisor.request(f"continue task {number}")
            await self.approve(self.supervisor.pending[1])
        retry.assert_awaited_once()
        self.assertEqual(self.store.task(number)["status"],"completed")
        self.assertEqual(len(self.infer_calls),1)
        self.assertEqual(dict(self.store.db.execute("SELECT * FROM budget WHERE task=?",(number,)).fetchone()),reservation)
        self.assertEqual((path.stat().st_ino,path.stat().st_mtime_ns),(before.st_ino,before.st_mtime_ns))

    async def test_repeated_pause_and_continue_records_one_specialist_start_and_one_reservation(self):
        path=self.workspace/"app.py"
        path.write_text("VALUE = 1\n")
        verifying=asyncio.Event()
        hang=[True]

        async def edit(*_):
            return json.dumps({"edits":{"app.py":"VALUE = 2\n"}}), 80, "fixture"

        async def check(_):
            if path.read_text() == "VALUE = 1\n":
                return True, VALUE_TEST_SUCCESS
            if hang[0]:
                verifying.set()
                await asyncio.Event().wait()
            return True, "Ran 1 test in 0.001s"

        self.infer_impl=edit
        with patch("nori.supervisor.run_checks",side_effect=check):
            await self.supervisor.request("fix tests in app.py")
            number,token,_=self.supervisor.pending
            await self.supervisor.approve(token)
            await asyncio.wait_for(verifying.wait(),3)
            for cycle in range(2):
                await self.supervisor.request(f"pause task {number}",source="voice")
                await self.approve(self.supervisor.pending[1])
                self.assertEqual(self.store.task(number)["status"],"paused")
                if cycle==0:
                    verifying.clear()
                    await self.supervisor.request(f"continue task {number}")
                    await self.supervisor.approve(self.supervisor.pending[1])
                    await asyncio.wait_for(verifying.wait(),3)
            hang[0]=False
            await self.supervisor.request(f"continue task {number}")
            await self.approve(self.supervisor.pending[1])
        self.assertEqual(self.store.task(number)["status"],"completed")
        events=[(e["agent"],e["message"]) for e in self.store.db.execute("SELECT agent,message FROM events WHERE task=?",(number,))]
        starts=[e for e in events if e[0]=="Specialist" and e[1].startswith("Started edit with ")]
        resumes=[e for e in events if e[1].startswith("Resumed verification only.")]
        self.assertEqual(len(starts),1)
        self.assertEqual(len(resumes),2)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM budget WHERE task=?",(number,)).fetchone()[0],1)
        self.assertEqual(len(self.infer_calls),1)

    async def test_same_verified_edit_reserves_less_for_a_smaller_input(self):
        observed = {}

        async def edit(*_):
            return json.dumps({"edits":{"app.py":"VALUE = 2\n"}}), 1000, "fixture-claude"

        self.infer_impl = edit
        for label, padding in (("small", ""), ("large", "# filler line\n" * 400)):
            path = self.workspace / "app.py"
            path.write_text("VALUE = 1\n" + padding)
            self.infer_calls.clear()
            self.store.set("provider", "claude")
            with patch("nori.supervisor.run_checks", return_value=(True, VALUE_TEST_SUCCESS)):
                await self.supervisor.request("fix tests in app.py")
                number, token, _ = self.supervisor.pending
                await self.approve(token)
            self.assertEqual(self.store.task(number)["status"], "completed")
            row = self.store.db.execute("SELECT reserved,actual FROM budget WHERE task=?", (number,)).fetchone()
            observed[label] = (len(self.infer_calls[-1][1].encode()), row["reserved"], row["actual"])
        self.assertLess(observed["small"][0], observed["large"][0])
        self.assertLess(observed["small"][1], observed["large"][1])
        # The fixture injects the actual figure, so it cannot show real provider usage.
        self.assertEqual(observed["small"][2], observed["large"][2])

    async def test_ambiguous_voice_target_needs_a_task_number(self):
        for name in ("parse.py","format.py"):
            self.store.new("fix calendar "+name,"codex",{"kind":"edit"},"paused")
        await self.supervisor.request("continue the calendar fix",source="voice")
        self.assertIsNone(self.supervisor.pending)
        self.assertIn("Task 2, Task 1",self.events[-1]["text"])
        self.assertEqual(self.infer_calls,[])

    async def test_resume_rejects_a_replaced_workspace_at_the_same_path(self):
        path=self.workspace/"app.py"
        path.write_text("VALUE = 1\n")
        await self.supervisor.request("fix app.py")
        number,token,_=self.supervisor.pending
        await self.supervisor.approve(token)
        await self.supervisor.pause(number)
        self.workspace.rename(self.base/"original")
        self.workspace.mkdir()
        path.write_text("VALUE = 1\n")
        await self.supervisor.request(f"continue task {number}")
        await self.approve(self.supervisor.pending[1])
        self.assertEqual(self.store.task(number)["status"],"blocked")
        self.assertIn("workspace has changed identity",self.store.task(number)["result"])
        self.assertEqual(self.infer_calls,[])
        self.assertEqual(path.read_text(),"VALUE = 1\n")

    async def test_approved_undo_recovers_after_inverse_lands_and_preserves_dirty_files(self):
        first=self.workspace/"one.txt"
        second=self.workspace/"two.txt"
        first.write_text("already dirty\n")
        first.chmod(0o640)
        second.write_text("different starting bytes\n")

        async def edit(*_):
            return json.dumps({"edits":{"one.txt":"agent edit one\n","two.txt":"agent edit two\n"}}), 80, "fixture"

        self.infer_impl=edit
        await self.supervisor.request("update one.txt and two.txt")
        number,token,_=self.supervisor.pending
        await self.approve(token)
        await self.supervisor.request(f"undo task {number}")
        control,token,_=self.supervisor.pending
        self.assertIn("two.txt · task change",self.supervisor.detail)
        self.assertIn("Model calls that will remain in usage: 1",self.supervisor.detail)
        self.assertEqual(second.read_text(),"agent edit two\n")

        class Interrupted(BaseException):
            pass

        replace=Workspace.replace
        def interrupted(ws,*args):
            replace(ws,*args)
            raise Interrupted()

        launch=self.supervisor.launch
        workers=[]
        def capture_worker(task_number):
            launch(task_number)
            workers.append(self.supervisor.worker)

        with patch.object(Workspace,"replace",interrupted), patch.object(self.supervisor,"launch",capture_worker):
            await self.supervisor.approve(token)
            with self.assertRaises(Interrupted):
                await workers[0]
        self.assertEqual(self.store.task(control)["status"],"running")
        self.assertEqual(second.read_text(),"different starting bytes\n")
        self.assertEqual(first.read_text(),"agent edit one\n")
        self.assertEqual(self.store.db.execute("SELECT restored FROM changes WHERE task=? AND path='two.txt'",(number,)).fetchone()[0],-1)
        before=second.stat()
        self.reopen()
        await self.supervisor.worker
        self.assertEqual((second.stat().st_ino,second.stat().st_mtime_ns),(before.st_ino,before.st_mtime_ns))
        self.assertEqual(first.read_text(),"already dirty\n")
        self.assertEqual(first.stat().st_mode & 0o777,0o640)
        self.assertEqual(self.store.task(number)["status"],"reverted")
        self.assertEqual(self.store.task(control)["status"],"completed")
        self.assertIn("1 model call(s) remain",self.store.task(control)["result"])
        await self.supervisor.dispatch("seen",str(control))
        await self.supervisor.close()
        self.reopen()
        self.assertIsNone(self.supervisor.worker)
        self.assertEqual(self.events,[])
        self.assertEqual(len(self.infer_calls),1)

    async def test_undo_conflict_offers_private_copy_without_touching_other_files(self):
        one=self.workspace/"one.txt"
        two=self.workspace/"two.txt"
        one.write_text("dirty one\n")
        two.write_text("dirty two\n")

        async def edit(*_):
            return json.dumps({"edits":{"one.txt":"edited one\n","two.txt":"edited two\n"}}), 80, "fixture"

        self.infer_impl=edit
        await self.supervisor.request("update one.txt and two.txt")
        number,token,_=self.supervisor.pending
        await self.approve(token)
        one.chmod(0o640)
        await self.supervisor.request(f"undo task {number}")
        control,token,_=self.supervisor.pending
        self.assertIn("one.txt · conflict",self.supervisor.detail)
        await self.approve(token)
        self.assertEqual(self.store.task(control)["status"],"blocked")
        self.assertEqual(one.stat().st_mode & 0o777,0o640)
        self.assertEqual(one.read_text(),"edited one\n")
        self.assertEqual(two.read_text(),"edited two\n")
        copy=self.state/"reports"/f"task-{control:06d}"/"recovery-2-one.txt"
        self.assertEqual(copy.read_text(),"dirty one\n")
        self.assertEqual(copy.stat().st_mode & 0o777,0o600)


if __name__ == "__main__":
    unittest.main()
