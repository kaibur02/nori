import asyncio
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from nori import desk_check
from nori.store import Store
from nori.supervisor import Supervisor


def journal(event, *, boot='old', invocation='service', **fields):
    return {'_BOOT_ID': boot, '_SYSTEMD_INVOCATION_ID': invocation,
            'MESSAGE': desk_check.PREFIX + json.dumps({'event': event, **fields})}


class DeskCheckTest(unittest.IsolatedAsyncioTestCase):
    def test_timings_keep_a_failed_cold_trial_and_count_receipts_by_boot(self):
        rows = [journal('release', trial=10, edge=500_000_010, gesture='hold'),
                journal('release', trial=20, edge=500_000_020, gesture='hold'),
                journal('cue', trial=20, ns=90_000_020),
                journal('recognition', trial=20, greeting=True),
                journal('speech-player', trial=20, started=1_400_000_020),
                journal('release', trial=30, edge=50, gesture='tap-start'),
                journal('receipt-sent', boot='new', receipt='14,15'),
                journal('receipt-seen', boot='new', receipt='15'),
                journal('receipt-seen', boot='new', receipt='150')]
        result = desk_check.summarize(rows, 15)
        timings, = result['timings']
        self.assertFalse(timings['first_trial']['recognized_greeting'])
        self.assertEqual(timings['warm_p95'], {
            'press_to_qt_frame_ack_ms': {'ms': 90, 'samples': 1},
            'release_to_player_spawn_ms': {'ms': 900, 'samples': 1},
        })
        self.assertEqual([row['event'] for row in result['staged_report_receipts']],
                         ['receipt-sent', 'receipt-seen'])

    async def test_hold_tags_the_frame_and_threads_the_trial_to_speech(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'state')
            store.set('workspace', directory)
            voice = AsyncMock()
            voice.finish.return_value = ('Hi Nori.', False)
            player_trials = []

            async def speak(_text):
                player_trials.append(desk_check.playback_trial.get())

            voice.speak.side_effect = speak
            core = Supervisor(store, lambda event: None, voice, None, None)
            try:
                with patch.object(desk_check, 'enabled', return_value=True), \
                        patch.object(desk_check, 'trace') as trace:
                    await core.press(10)
                    self.assertEqual(core.event['desk_cue'], '10')
                    await core.release(600_000_010)
                    await core.foreground
                    await core.speech
                    trace.assert_any_call('recognition', trial=10, greeting=True,
                                          first_word_hi=True, has_text=True)
                self.assertEqual(player_trials, [10])
                self.assertIsNone(desk_check.playback_trial.get())
            finally:
                await core.close()
                store.db.close()

    async def test_bundle_survives_disconnect_and_keeps_prior_boot_receipts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / 'desk-check/current'
            send = AsyncMock(side_effect=[
                {'phase': 'hidden'}, {'task': 15}, {'phase': 'hidden'},
                ConnectionRefusedError('stopped'), ConnectionRefusedError('stopped'),
            ])
            receipt = dict(journal('receipt-seen', receipt='15'),
                           __CURSOR='one', __REALTIME_TIMESTAMP='10')
            with patch.multiple(desk_check, STATE=root, MARKER=marker), \
                    patch.object(desk_check, 'run_command', return_value={'exit': 0}), \
                    patch.object(desk_check, 'journal_since', side_effect=[
                        ([], ''), ([receipt], ''), ([], ''), ([], ''),
                    ]), patch.object(desk_check.asyncio, 'sleep', new=AsyncMock()):
                await desk_check.collect('start', send)
                await desk_check.collect('stage-reboot', send)
                (root / 'STOPPED').touch()
                await desk_check.collect('wait-stop', send)
                bundle_path = marker.parent / json.loads(marker.read_text())

            bundle = json.loads(bundle_path.read_text())
            self.assertEqual(stat.S_IMODE(bundle_path.stat().st_mode), 0o600)
            self.assertEqual(bundle['staged_task'], 15)
            self.assertEqual(len(bundle['summary']['staged_report_receipts']), 1)
            self.assertEqual([s['action'] for s in bundle['snapshots']],
                             ['start', 'stage-reboot', 'wait-stop', 'after-45-seconds'])
            self.assertTrue(bundle['snapshots'][-1]['latch'])
            self.assertEqual(bundle['snapshots'][-1]['state'], {'error': 'stopped'})

    async def test_demo_job_is_local_and_pauses_on_emergency_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'state')
            store.set('workspace', directory)
            core = Supervisor(store, lambda event: None, AsyncMock(), None, None)
            try:
                with patch.object(desk_check, 'enabled', return_value=False):
                    with self.assertRaisesRegex(ValueError, 'Start the desk check'):
                        await core.dispatch('desk-demo-job')
                with patch.object(desk_check, 'enabled', return_value=True):
                    reply = await core.dispatch('desk-demo-job')
                    with self.assertRaisesRegex(ValueError, 'idle'):
                        await core.dispatch('desk-demo-job')
                number = reply['task']
                self.assertEqual(core.work_id, number)
                # Let the worker enter its bounded sleep before stopping.
                await asyncio.sleep(0)
                self.assertEqual(store.task(number)['status'], 'running')
                await core.close(emergency=True)
                row = store.task(number)
                self.assertEqual((row['status'], row['attempts']), ('paused', 1))
                self.assertEqual(store.db.execute('SELECT count(*) FROM changes').fetchone()[0], 0)
                self.assertEqual(store.db.execute('SELECT count(*) FROM budget').fetchone()[0], 0)
            finally:
                store.db.close()
