"""S5.9 reboot-recovery drill on a private service.

A real `nori serve` process runs with isolated state and runtime folders, and shims ahead of PATH replace
`systemctl`, `loginctl` and `gdbus`, so nothing here reaches the installed `nori.service`, the journal or
the compositor. A reboot is simulated as a power loss: SIGKILL to the whole process group of the service,
then a fresh service on the same state folder. The machine is never rebooted.

Two fixtures stand in for things a private service cannot have. The launcher replaces the provider adapter
(no network) and the sandboxed project check (so the drill can hold verification open at a known moment).
Everything else, including recover(), the store, the control socket and the latch, is the shipped code.
"""
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

from test_emergency_stop import GDBUS, LOGINCTL, SYSTEMCTL, alive, wait_for

ROOT = Path(__file__).resolve().parent.parent

LAUNCHER = '''
import asyncio, json, os, sys, time
sys.path.insert(0, ROOT)
marks = MARKS
import nori.providers, nori.supervisor, nori.cli

def mark(name, text='x'):
    with open(marks + '/' + name, 'a') as f: f.write(text + '\\n')

async def infer(provider, prompt, strong, max_output):
    mark('infer.runs', provider)
    if "You are Nori" not in prompt or 'specialist' not in prompt:
        raise RuntimeError('unexpected model call: ' + prompt[:60])
    if os.path.exists(marks + '/infer.hang'):
        mark('infer.started')
        await asyncio.Event().wait()
    return json.dumps({'edits': {'app.py': 'VALUE = 2\\n'}, 'result': 'bumped'}), 80, 'fixture-model'

async def run_checks(ws):
    data, _ = ws.read('app.py')
    if data == b'VALUE = 1\\n':
        mark('baseline.runs')
        return True, 'Ran 1 test in 0.001s\\nOK'
    mark('verify.runs')
    if os.path.exists(marks + '/verify.hang'):
        mark('verify.started')
        await asyncio.Event().wait()
    return True, 'Ran 1 test in 0.001s\\nOK'

nori.providers.infer = infer
nori.supervisor.run_checks = run_checks
sys.argv = ['nori'] + sys.argv[1:]
raise SystemExit(nori.cli.main())
'''

# Records every event the service sends, and acknowledges each delivered report like the real overlay.
OVERLAY = '''
import json, os, sys
marks = MARKS
with open(marks + '/overlay.runs', 'a') as f: f.write('x\\n')
open(marks + '/overlay.pid', 'w').write(str(os.getpid()))
for line in sys.stdin:
    with open(marks + '/overlay.events', 'a') as f: f.write(line)
    event = json.loads(line)
    if event.get('receipt') and event.get('phase') in ('report', 'paused'):
        print(json.dumps({'cmd': 'seen', 'value': event['receipt']}), flush=True)
'''


class RebootRecoveryDrill(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='nori-reboot-')
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.marks, self.shims = base / 'marks', base / 'shims'
        self.state, self.runtime = base / 'state/nori', base / 'runtime'
        self.workspace = base / 'workspace'
        for folder in (self.marks, self.shims, self.workspace):
            folder.mkdir()
        self.runtime.mkdir(mode=0o700)
        for name, body in (('loginctl', LOGINCTL), ('gdbus', GDBUS), ('systemctl', SYSTEMCTL),
                           ('overlay', OVERLAY)):
            path = self.shims / name
            path.write_text(f'#!{sys.executable}\nMARKS = {str(self.marks)!r}\n{textwrap.dedent(body)}')
            path.chmod(0o700)
        self.launcher = base / 'launcher.py'
        self.launcher.write_text(f'ROOT = {str(ROOT)!r}\nMARKS = {str(self.marks)!r}\n' + LAUNCHER)
        (self.workspace / 'app.py').write_text('VALUE = 1\n')
        from nori.store import Store
        store = Store(self.state)
        store.set('workspace', str(self.workspace))
        store.set('muted', True)
        store.db.close()
        (self.marks / 'verify.hang').write_text('')
        self.env = dict(os.environ, HOME=str(base), XDG_STATE_HOME=str(base / 'state'),
                        XDG_RUNTIME_DIR=str(self.runtime), NORI_UI=str(self.shims / 'overlay'), NORI_MODEL_CHECK='0',
                        PATH=f'{self.shims}{os.pathsep}{os.environ["PATH"]}')
        self.env.pop('NORI_REQUIRE_WAYLAND', None)
        self.spawned = []
        self.addCleanup(self.kill_everything)

    def kill_everything(self):
        for process in self.spawned:
            try: os.killpg(process.pid, signal.SIGKILL)
            except OSError: pass
            process.wait()
            for pipe in (process.stdout, process.stderr):
                if pipe: pipe.close()
        for path in self.marks.glob('*.pid'):
            try: os.kill(int(path.read_text()), signal.SIGKILL)
            except (OSError, ValueError): pass

    # Helpers ---------------------------------------------------------------------------------------
    def cli(self, *args, timeout=30):
        return subprocess.run([sys.executable, '-m', 'nori.cli', *args], env=self.env, cwd=ROOT,
                              capture_output=True, text=True, timeout=timeout)

    def start_service(self):
        for stale in self.marks.glob('overlay.pid'):
            stale.unlink()
        process = subprocess.Popen([sys.executable, str(self.launcher), 'serve'], env=self.env, cwd=ROOT,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   start_new_session=True)
        self.spawned.append(process)
        socket_path = self.runtime / 'nori/control.sock'
        wait_for(lambda: self.mark_pid('overlay') or process.poll() is not None, 15, 'the service overlay')
        self.assertIsNone(process.poll(), process.stderr.read() if process.poll() is not None else '')
        wait_for(socket_path.exists, 5, 'the service socket')
        return process

    def mark_pid(self, name):
        path = self.marks / f'{name}.pid'
        return int(path.read_text()) if path.exists() and path.read_text().strip() else None

    def lines(self, name):
        path = self.marks / name
        return path.read_text().splitlines() if path.exists() else []

    def database(self):
        db = sqlite3.connect(f'file:{self.state}/tasks.sqlite3?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
        return db

    def card(self):
        event = json.loads(self.cli('state').stdout)
        return event if event.get('phase') == 'confirm' else None

    def ask_and_approve(self, text):
        self.assertEqual(self.cli('text', text).returncode, 0)
        proposal = wait_for(self.card, 10, 'the approval card')
        approval = self.cli('approve', proposal['proposal'])
        self.assertEqual(approval.returncode, 0, approval.stderr)

    def start_edit_and_hold_verification(self):
        """An approved edit whose writes landed. Verification is held open so a power loss can hit it."""
        service = self.start_service()
        self.ask_and_approve('fix tests in app.py')
        wait_for(lambda: self.lines('verify.started'), 15, 'the verification check to start')
        with self.database() as db:
            task = db.execute('SELECT id,status,attempts,deadline FROM tasks').fetchone()
        self.assertEqual((task['status'], task['attempts']), ('running', 1))
        return service, task['id']

    def snapshot(self, number):
        with self.database() as db:
            budget = [tuple(r) for r in db.execute(
                'SELECT id,at,task,provider,reserved,actual,context_id FROM budget ORDER BY id')]
            changes = [tuple(r) for r in db.execute('SELECT path,after,restored FROM changes WHERE task=?', (number,))]
            used = db.execute('SELECT COALESCE(SUM(COALESCE(actual,reserved)),0) FROM budget').fetchone()[0]
        stat = (self.workspace / 'app.py').stat()
        return dict(budget=budget, changes=changes, used=used,
                    file=((self.workspace / 'app.py').read_text(), stat.st_ino, stat.st_mtime_ns))

    def usage(self):
        """The ledger figures `nori usage` reports: measured tokens, and reserved tokens whose usage is unknown."""
        with self.database() as db:
            return tuple(db.execute('SELECT COALESCE(SUM(actual),0),'
                                    'COALESCE(SUM(CASE WHEN actual IS NULL THEN reserved ELSE 0 END),0) FROM budget').fetchone())

    def power_loss(self, service):
        """SIGKILL the whole process group: the service, its overlay and anything else in the group."""
        overlay = self.mark_pid('overlay')
        os.killpg(service.pid, signal.SIGKILL)
        self.assertEqual(service.wait(10), -signal.SIGKILL)
        wait_for(lambda: not alive(overlay), 5, 'the overlay to die with the group')
        with self.database() as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def shut_down(self, service):
        os.kill(service.pid, signal.SIGTERM)
        self.assertEqual(service.wait(15), 0, service.stderr.read())

    def report_deliveries(self, number):
        events = [json.loads(line) for line in self.lines('overlay.events')]
        return [e for e in events if e.get('receipt') == str(number)]

    def assert_one_run_and_one_report(self, number, before):
        """The task finished from its checkpoint: no second specialist call, one report, same reservation."""
        with self.database() as db:
            task = db.execute('SELECT status,attempts,reported,result FROM tasks WHERE id=?', (number,)).fetchone()
            self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0], 1)
            self.assertEqual(task['status'], 'completed', task['result'])
            messages = [(e['agent'], e['message']) for e in db.execute(
                'SELECT agent,message FROM events WHERE task=? ORDER BY id', (number,))]
            self.assertEqual(len([m for a, m in messages if a == 'Specialist' and m.startswith('Started edit with ')]), 1)
            self.assertEqual(len([m for a, m in messages if m.startswith('Resumed verification only.')]), 1)
            self.assertEqual(db.execute("SELECT count(*) FROM tool_uses WHERE task=? AND tool='task.report'",
                                        (number,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM tool_uses WHERE task=? AND tool='project.check'",
                                        (number,)).fetchone()[0], 3)  # baseline, the held one, the resumed one
        self.assertEqual(len(self.lines('infer.runs')), 1)
        self.assertEqual(len(self.lines('baseline.runs')), 1)
        self.assertEqual(len(self.lines('verify.runs')), 2)  # one held by the power loss, one after it
        reports = sorted((self.state / 'reports').glob('*/report.json'))
        self.assertEqual([p.parent.name for p in reports], [f'task-{number:06d}'])
        report = json.loads(reports[0].read_text())
        self.assertEqual((report['task'], report['status']), (number, 'completed'))
        self.assertEqual(sum(t['tool'] == 'task.report' for t in report['tools']), 1)
        self.assertEqual(len(report['model_calls']), 1)
        self.assertTrue(report['check']['passed'])
        after = self.snapshot(number)
        # The reservation row is the same row with the same figures, and the workspace was not rewritten.
        self.assertEqual(after['budget'], before['budget'])
        self.assertEqual(after['used'], before['used'])
        self.assertEqual(after['changes'], before['changes'])
        self.assertEqual(after['file'], before['file'])
        self.assertEqual(before['file'][0], 'VALUE = 2\n')

    def test_model_pair_default_switch_and_persistence(self):
        service = self.start_service()

        def pair(*args):
            result = self.cli('model-pair', *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        opencode = dict(provider='opencode', companion='hy4-flash-free', specialist='beam-free')
        claude = dict(provider='claude', companion='claude-haiku-5-5', specialist='claude-sonnet-5-5')
        codex = dict(provider='codex', companion='gpt-6-luna', specialist='gpt-6.2-astra')
        self.assertEqual(pair(), opencode)
        with self.database() as db:
            self.assertIsNone(db.execute("SELECT value FROM settings WHERE key='provider'").fetchone())
        self.assertEqual(pair('claude'), claude)
        self.assertEqual(pair(), claude)
        rejected = self.cli('model-pair', 'unknown')
        self.assertEqual(rejected.returncode, 1)
        self.assertIn('nori model-pair', rejected.stderr)
        self.assertEqual(pair(), claude)
        with self.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)

        self.assertEqual(self.cli('text', 'create a note saying keep this proposed').returncode, 0)
        proposal = wait_for(self.card, 10, 'the approval card')
        self.assertEqual(pair('codex'), codex)
        self.assertEqual(self.card()['proposal'], proposal['proposal'])
        with self.database() as db:
            self.assertEqual(db.execute('SELECT provider FROM tasks').fetchone()[0], 'claude')
            saved = db.execute("SELECT value FROM settings WHERE key='provider'").fetchone()
            self.assertEqual(json.loads(saved[0]), 'codex')
        self.assertEqual(self.cli('cancel-proposal', proposal['proposal']).returncode, 0)
        self.shut_down(service)

        service = self.start_service()
        self.assertEqual(pair(), codex)
        self.assertEqual(pair('opencode'), opencode)
        self.shut_down(service)
        self.assertEqual(self.lines('infer.runs'), [])

    def test_staged_reboot_report_survives_restart_and_is_delivered_once(self):
        service = self.start_service()
        self.assertEqual(self.cli('text', 'create a note saying keep this proposed').returncode, 0)
        proposal = wait_for(self.card, 10, 'the approval card')

        staged = self.cli('stage-reboot-report')
        self.assertEqual(staged.returncode, 0, staged.stderr)
        result = json.loads(staged.stdout)
        number = result['task']
        self.assertEqual(result['delivery'], 'next service start')
        self.assertEqual(self.cli('stage-reboot-report').stdout, staged.stdout)
        self.assertEqual(self.card()['proposal'], proposal['proposal'])
        self.assertEqual(self.cli('cancel-proposal', proposal['proposal']).returncode, 0)

        # Ordinary replies still reach the overlay while the staged receipt is held.
        self.assertEqual(self.cli('text', 'hi nori').returncode, 0)
        greeting = number + 1
        wait_for(lambda: self.report_deliveries(greeting), 10, 'the ordinary greeting')
        time.sleep(4)  # let the saved-report delivery loop run before the simulated reboot
        self.assertEqual(self.report_deliveries(number), [])
        with self.database() as db:
            task = db.execute('SELECT status,reported FROM tasks WHERE id=?', (number,)).fetchone()
            self.assertEqual(tuple(task), ('completed', 0))
            self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0], 3)
            self.assertEqual(db.execute('SELECT count(*) FROM changes').fetchone()[0], 0)
        self.assertEqual(self.usage(), (0, 0))
        self.assertEqual(self.lines('infer.runs'), [])
        self.assertEqual([path.name for path in self.workspace.iterdir()], ['app.py'])
        saved = self.cli('report', str(number))
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertIn('Reboot delivery test completed.', saved.stdout)

        self.power_loss(service)
        restarted = self.start_service()
        delivered = wait_for(lambda: self.report_deliveries(number), 10, 'the staged report')
        self.assertIn('Reboot delivery test completed.', delivered[0]['text'])

        def acknowledged():
            with self.database() as db:
                return db.execute('SELECT reported FROM tasks WHERE id=?', (number,)).fetchone()[0] == 1

        wait_for(acknowledged, 10, 'the staged report acknowledgement')
        time.sleep(4)
        self.assertEqual(len(self.report_deliveries(number)), 1)
        self.assertEqual(self.usage(), (0, 0))
        self.assertEqual(self.lines('infer.runs'), [])
        self.shut_down(restarted)

    # (a) A verified checkpoint ----------------------------------------------------------------------
    def test_power_loss_during_verification_resumes_from_the_checkpoint_with_one_report(self):
        service, number = self.start_edit_and_hold_verification()
        with self.database() as db:
            state = json.loads(db.execute('SELECT state FROM checkpoints WHERE task=?', (number,)).fetchone()[0])
            self.assertTrue(state['baseline_check']['passed'])
            self.assertIsNone(state['specialist_result'])
            self.assertNotIn('check', state)
            self.assertEqual(db.execute('SELECT count(*) FROM changes WHERE task=?', (number,)).fetchone()[0], 1)
        before = self.snapshot(number)
        self.assertEqual(before['budget'][0][4:6], (before['budget'][0][4], 80))
        usage_before = self.usage()
        self.assertEqual(self.report_deliveries(number), [])

        self.power_loss(service)
        # The kill left no final report and a stale socket file. The new service must cope with both.
        self.assertEqual(self.snapshot(number), before)
        self.assertTrue((self.state / 'reports' / f'task-{number:06d}').exists())
        self.assertFalse((self.state / 'STOPPED').exists())
        (self.marks / 'verify.hang').unlink()

        restarted = self.start_service()
        wait_for(lambda: self.report_deliveries(number), 15, 'the one report')
        wait_for(lambda: self.database().execute('SELECT reported FROM tasks').fetchone()[0] == 1, 10,
                 'the overlay acknowledgement')
        time.sleep(4)  # long enough for the delivery loop to run again and show any duplicate
        self.assertEqual(len(self.report_deliveries(number)), 1, self.lines('overlay.events'))
        self.assert_one_run_and_one_report(number, before)
        self.assertEqual(self.usage(), usage_before)
        with self.database() as db:
            self.assertEqual(db.execute('SELECT attempts FROM tasks').fetchone()[0], 2)
        self.shut_down(restarted)
        for name in ('overlay',):
            wait_for(lambda: not alive(self.mark_pid(name)), 5, f'the {name} to stop')

    def test_power_loss_past_the_deadline_pauses_then_continue_runs_only_the_pending_check(self):
        service, number = self.start_edit_and_hold_verification()
        before = self.snapshot(number)
        usage_before = self.usage()
        self.power_loss(service)
        # A reboot that takes longer than the three-minute approval window. Only the stored deadline is changed.
        db = sqlite3.connect(self.state / 'tasks.sqlite3')
        with db:
            db.execute('UPDATE tasks SET deadline=? WHERE id=?', (time.time() - 5, number))
        db.close()
        (self.marks / 'verify.hang').unlink()

        restarted = self.start_service()
        paused = wait_for(lambda: self.database().execute(
            "SELECT result FROM tasks WHERE status='paused'").fetchone(), 15, 'the paused task')
        self.assertIn('Interrupted', paused['result'])
        time.sleep(1)
        self.assertEqual(len(self.lines('verify.runs')), 1)  # nothing re-ran on its own
        self.assertEqual(len(self.lines('infer.runs')), 1)
        self.assertEqual(self.snapshot(number), before)
        self.assertEqual(self.usage(), usage_before)

        self.ask_and_approve(f'continue task {number}')
        wait_for(lambda: self.database().execute("SELECT status FROM tasks WHERE id=?", (number,)).fetchone()[0]
                 == 'completed', 15, 'the continued task')
        with self.database() as db:
            stops = db.execute("SELECT count(*) FROM tool_uses WHERE task=? AND tool='task.report'", (number,)).fetchone()[0]
            self.assertEqual(db.execute("SELECT status FROM tasks WHERE id=?", (number,)).fetchone()[0], 'completed')
            continuation = db.execute("SELECT count(*) FROM tasks WHERE id!=?", (number,)).fetchone()[0]
        self.assertEqual(len(self.lines('infer.runs')), 1)
        self.assertEqual(len(self.lines('verify.runs')), 2)
        self.assertEqual(len(self.lines('baseline.runs')), 1)
        after = self.snapshot(number)
        self.assertEqual((after['budget'], after['used'], after['file']), (before['budget'], before['used'], before['file']))
        # One interim "paused" report from the recovery, then the final one. The control task is its own row.
        self.assertEqual(stops, 2)
        self.assertEqual(continuation, 1)
        self.shut_down(restarted)

    def test_power_loss_during_the_specialist_call_stays_paused_and_keeps_the_reservation(self):
        (self.marks / 'infer.hang').write_text('')
        service = self.start_service()
        self.ask_and_approve('fix tests in app.py')
        wait_for(lambda: self.lines('infer.started'), 15, 'the specialist call')
        with self.database() as db:
            number = db.execute('SELECT id FROM tasks').fetchone()[0]
            held = [tuple(r) for r in db.execute('SELECT reserved,actual FROM budget')]
        self.assertEqual(len(held), 1)
        self.assertIsNone(held[0][1])  # unknown usage: the reservation stays charged
        self.power_loss(service)
        (self.marks / 'infer.hang').unlink()
        restarted = self.start_service()
        paused = wait_for(lambda: self.database().execute(
            "SELECT status,result,attempts FROM tasks WHERE status='paused'").fetchone(), 15, 'the paused task')
        self.assertIn('Interrupted', paused['result'])
        time.sleep(1)
        self.assertEqual(len(self.lines('infer.runs')), 1)  # no second model call
        with self.database() as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT reserved,actual FROM budget')], held)
        self.assertEqual((self.workspace / 'app.py').read_text(), 'VALUE = 1\n')
        self.assertEqual(self.usage(), (0, held[0][0]))
        self.shut_down(restarted)

    # (b) A latched emergency stop -------------------------------------------------------------------
    def test_latched_stop_survives_power_loss_and_nothing_starts_until_relaunch(self):
        service, number = self.start_edit_and_hold_verification()
        # Power fails just after the latch reached the disk, before the service had stopped its task.
        latch = subprocess.run([sys.executable, '-c', 'from nori.cli import latch; latch()'], env=self.env,
                               cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(latch.returncode, 0, latch.stderr)
        self.assertTrue((self.state / 'STOPPED').exists())
        self.power_loss(service)
        before = self.snapshot(number)
        with self.database() as db:
            task_before = tuple(db.execute('SELECT status,attempts FROM tasks').fetchone())
            events_before = db.execute('SELECT count(*) FROM events').fetchone()[0]
            uses_before = db.execute('SELECT count(*) FROM tool_uses').fetchone()[0]
        (self.marks / 'verify.hang').unlink()
        counters = lambda: {n: len(self.lines(n)) for n in
                            ('overlay.runs', 'infer.runs', 'baseline.runs', 'verify.runs')}
        launched = counters()

        # Two "boots" with the latch in place. The unit would start `nori serve` each time.
        for _ in range(2):
            boot = subprocess.run([sys.executable, str(self.launcher), 'serve'], env=self.env, cwd=ROOT,
                                  capture_output=True, text=True, timeout=15)
            self.assertEqual((boot.returncode, boot.stdout, boot.stderr), (0, '', ''))
        time.sleep(1)
        self.assertEqual(counters(), launched)
        self.assertEqual(self.cli('text', 'fix tests in app.py').returncode, 1)  # stale socket, nobody listening
        self.assertTrue((self.state / 'STOPPED').exists())
        self.assertEqual(self.lines('systemctl.log'), [])
        with self.database() as db:
            self.assertEqual(tuple(db.execute('SELECT status,attempts FROM tasks').fetchone()), task_before)
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0], events_before)
        self.assertEqual(self.snapshot(number), before)

        # An explicit relaunch clears the latch and asks systemd to start the unit.
        relaunch = self.cli('relaunch')
        self.assertEqual(relaunch.returncode, 0, relaunch.stderr)
        self.assertFalse((self.state / 'STOPPED').exists())
        self.assertEqual(self.lines('systemctl.log'), ['--user start nori.service'])
        restarted = self.start_service()
        time.sleep(3)
        # The stop was the user's decision. The relaunch starts Nori. It must not restart the stopped task.
        self.assertEqual(counters()['verify.runs'], launched['verify.runs'], 'relaunch resumed the stopped task')
        self.assertEqual(counters()['infer.runs'], launched['infer.runs'])
        with self.database() as db:
            task = db.execute('SELECT status,attempts,result FROM tasks').fetchone()
        self.assertEqual((task['status'], task['attempts']), ('paused', 1), task['result'])
        self.assertIn('Emergency stop', task['result'])
        with self.database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tool_uses WHERE tool='task.report'").fetchone()[0], 1)
        self.assertEqual(self.snapshot(number)['budget'], before['budget'])
        self.assertEqual(self.snapshot(number)['file'], before['file'])
        self.shut_down(restarted)


if __name__ == '__main__':
    unittest.main()
