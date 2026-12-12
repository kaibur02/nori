"""S5.8 emergency-stop drill on a private service.

A real `nori serve` process runs with isolated state and runtime folders. A shim directory ahead of
PATH replaces `codex`, `systemctl`, `loginctl` and `gdbus`, so nothing here can reach the installed
`nori.service`, a live provider or the compositor. The overlay is a stub that the drill freezes.
"""
import json
import os
import re
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent

WORKER = '''
import os, subprocess, sys, time
marks = MARKS
with open(marks + '/worker.runs', 'a') as f: f.write('x\\n')
child = subprocess.Popen([sys.executable, '-c', """
import os, sys, time
open(sys.argv[1] + '/child.pid', 'w').write(str(os.getpid()))
time.sleep(600)
""", marks])
open(marks + '/worker.pid', 'w').write(str(os.getpid()))
child.wait()
'''

OVERLAY = '''
import os, sys
marks = MARKS
with open(marks + '/overlay.runs', 'a') as f: f.write('x\\n')
open(marks + '/overlay.pid', 'w').write(str(os.getpid()))
for _ in sys.stdin: pass
'''

LOGINCTL = '''
import sys
print('1' if 'show-user' in sys.argv else 'LockedHint=no\\nActive=yes')
'''

GDBUS = '''
import time
time.sleep(600)
'''

# Stands in for `systemctl --user`. `stop` terminates only the private service. A real unit would
# add SIGKILL and cgroup cleanup after TimeoutStopSec, which this stub does not model.
SYSTEMCTL = '''
import os, signal, sys, time
marks = MARKS
with open(marks + '/systemctl.log', 'a') as f: f.write(' '.join(sys.argv[1:]) + '\\n')
if sys.argv[1:] == ['--user', 'stop', 'nori.service']:
    pid = int(open(marks + '/service.pid').read())
    try: os.kill(pid, signal.SIGTERM)
    except ProcessLookupError: sys.exit(0)
    hung = os.path.exists(marks + '/service.hung')
    for _ in range(300):
        try: os.kill(pid, 0)
        except ProcessLookupError: sys.exit(0)
        try:
            if open(f'/proc/{pid}/stat').read().rsplit(')', 1)[1].split()[0] == 'Z': sys.exit(0)
        except OSError: sys.exit(0)
        time.sleep(0.05)
        if hung and _ == 20: os.kill(pid, signal.SIGKILL)
    sys.exit(1)
'''


def alive(pid):
    try:
        state = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != 'Z'


def wait_for(condition, seconds=10, message='condition'):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f'Timed out waiting for {message}.')


class EmergencyStopDrill(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='nori-estop-')
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.marks, self.shims = base / 'marks', base / 'shims'
        self.state, self.runtime = base / 'state/nori', base / 'runtime'
        self.workspace = base / 'workspace'
        # A SIGKILLed service cannot clean up its nori-provider-* work directory. Point TMPDIR at the
        # test's own folder so that leftover is removed with it instead of piling up in /tmp.
        self.tmp = base / 'tmp'
        for folder in (self.marks, self.shims, self.workspace, self.tmp):
            folder.mkdir()
        self.runtime.mkdir(mode=0o700)
        for name, body in (('codex', WORKER), ('loginctl', LOGINCTL), ('gdbus', GDBUS),
                           ('systemctl', SYSTEMCTL), ('overlay', OVERLAY)):
            path = self.shims / name
            path.write_text(f'#!{sys.executable}\nMARKS = {str(self.marks)!r}\n{textwrap.dedent(body)}')
            path.chmod(0o700)
        (self.workspace / 'app.py').write_text('VALUE = 1\n')
        from nori.store import Store
        store = Store(self.state)
        store.set('workspace', str(self.workspace))
        store.set('muted', True)
        store.set('provider', 'codex')  # The owned worker is the Codex shim.
        store.db.close()
        self.env = dict(os.environ, HOME=str(base), XDG_STATE_HOME=str(base / 'state'),
                        XDG_RUNTIME_DIR=str(self.runtime), TMPDIR=str(self.tmp), NORI_UI=str(self.shims / 'overlay'), NORI_MODEL_CHECK='0',
                        PATH=f'{self.shims}{os.pathsep}{os.environ["PATH"]}')
        self.env.pop('NORI_REQUIRE_WAYLAND', None)
        self.spawned = []
        self.addCleanup(self.kill_everything)

    def kill_everything(self):
        for pid in [int(p.read_text()) for p in self.marks.glob('*.pid') if p.read_text().strip()]:
            for sig in (signal.SIGCONT, signal.SIGKILL):
                try: os.kill(pid, sig)
                except OSError: pass
        for process in self.spawned:
            try: os.killpg(process.pid, signal.SIGKILL)
            except OSError: pass
            process.wait()
            for pipe in (process.stdout, process.stderr):
                if pipe: pipe.close()

    def mark_pid(self, name):
        path = self.marks / f'{name}.pid'
        return int(path.read_text()) if path.exists() and path.read_text().strip() else None

    def cli(self, *args, timeout=30):
        return subprocess.run([sys.executable, '-m', 'nori.cli', *args], env=self.env, cwd=ROOT,
                              capture_output=True, text=True, timeout=timeout)

    def start_service(self):
        process = subprocess.Popen([sys.executable, '-m', 'nori.cli', 'serve'], env=self.env, cwd=ROOT,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   start_new_session=True)
        self.spawned.append(process)
        (self.marks / 'service.pid').write_text(str(process.pid))
        socket_path = self.runtime / 'nori/control.sock'
        wait_for(lambda: socket_path.exists() or process.poll() is not None, 15, 'the private service socket')
        self.assertIsNone(process.poll(), process.stderr.read() if process.poll() is not None else '')
        wait_for(lambda: self.mark_pid('overlay'), 5, 'the stub overlay')
        return process

    def database(self):
        db = sqlite3.connect(f'file:{self.state}/tasks.sqlite3?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
        return db

    def run_edit_with_frozen_overlay(self):
        """Start the service, an independent session and an owned worker with a child. Freeze the overlay."""
        service = self.start_service()
        # An independent session: a different session leader that Nori did not start.
        independent = subprocess.Popen([sys.executable, '-c', textwrap.dedent('''
            import subprocess, sys, time
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])
            print(child.pid, flush=True)
            time.sleep(600)
        ''')], stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.spawned.append(independent)
        independent_child = int(independent.stdout.readline())
        self.assertNotEqual(os.getsid(independent.pid), os.getsid(service.pid))

        reply = self.cli('text', 'fix app.py')
        self.assertEqual(reply.returncode, 0, (reply.stdout, reply.stderr))
        def card():
            event = json.loads(self.cli('state').stdout)
            return event if event.get('phase') == 'confirm' else None

        proposal = wait_for(card, 10, 'the approval card')
        approval = self.cli('approve', proposal['proposal'])
        self.assertEqual(approval.returncode, 0, approval.stderr)
        worker = wait_for(lambda: self.mark_pid('worker'), 10, 'the owned worker')
        child = wait_for(lambda: self.mark_pid('child'), 10, 'the worker child')
        overlay = self.mark_pid('overlay')
        self.assertTrue(alive(worker) and alive(child))
        with self.database() as db:
            row = db.execute('SELECT id,status,attempts FROM tasks').fetchone()
        self.assertEqual((row['status'], row['attempts']), ('running', 1))

        os.kill(overlay, signal.SIGSTOP)
        wait_for(lambda: Path(f'/proc/{overlay}/stat').read_text().rsplit(')', 1)[1].split()[0] == 'T', 5,
                 'the overlay to freeze')
        return service, row['id'], dict(worker=worker, child=child, overlay=overlay,
                                        independent=independent.pid, independent_child=independent_child)

    def test_emergency_stop_with_frozen_overlay_owned_worker_and_independent_session(self):
        service, number, pids = self.run_edit_with_frozen_overlay()

        started = time.monotonic()
        stop = self.cli('emergency', timeout=40)
        elapsed = time.monotonic() - started
        unit = (ROOT / 'desktop/nori.service.in').read_text()
        limit = int(re.search(r'^TimeoutStopSec=(\d+)$', unit, re.M)[1])
        # systemd would SIGKILL the unit after this long, so the clean path must beat it with margin.
        self.assertLess(elapsed, limit - 1, f'emergency took {elapsed:.1f} s against TimeoutStopSec={limit}')
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertIn('Nori is stopped', stop.stdout)
        self.assertEqual(service.wait(15), 0, service.stderr.read())

        # The owned worker and its child stop. The frozen overlay is reaped too.
        for name in ('worker', 'child', 'overlay'):
            wait_for(lambda: not alive(pids[name]), 5, f'the {name} to stop')
        # Nori did not own the independent session, so it keeps running.
        self.assertTrue(alive(pids['independent']))
        self.assertTrue(alive(pids['independent_child']))

        # Exactly one report per agent. Nori's own stop path closed the task, so the CLI fallback stayed idle.
        with self.database() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0], 1)
            task = db.execute('SELECT status,attempts,result FROM tasks WHERE id=?', (number,)).fetchone()
            self.assertEqual((task['status'], task['attempts']), ('paused', 1))
            self.assertIn('Emergency stop', task['result'])
            messages = [(e['agent'], e['message']) for e in
                        db.execute('SELECT agent,message FROM events WHERE task=?', (number,))]
            for agent in ('Specialist', 'Nori'):
                stops = [m for a, m in messages if a == agent and 'Emergency stop' in m]
                self.assertEqual(len(stops), 1, (agent, messages))
            self.assertFalse([m for _, m in messages if 'Stop fallback' in m], messages)
            self.assertEqual(db.execute("SELECT count(*) FROM tool_uses WHERE task=? AND tool='task.report'",
                                        (number,)).fetchone()[0], 1)
        reports = sorted((self.state / 'reports').glob('*/report.json'))
        self.assertEqual([p.parent.name for p in reports], [f'task-{number:06d}'])
        report = json.loads(reports[0].read_text())
        self.assertEqual((report['task'], report['status']), (number, 'paused'))
        self.assertEqual(sum(t['tool'] == 'task.report' for t in report['tools']), 1)
        self.assertEqual(len({t['agent_id'] for t in report['tools'] if t['tool'] == 'task.report'}), 1)

        # The latch blocks a restart of the service and every command until an explicit relaunch.
        self.assertTrue((self.state / 'STOPPED').exists())
        self.assertEqual((self.marks / 'systemctl.log').read_text().split('\n')[:-1],
                         ['--user stop nori.service'])
        launches = lambda name: len((self.marks / name).read_text().splitlines())
        second = subprocess.run([sys.executable, '-m', 'nori.cli', 'serve'], env=self.env, cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual((second.returncode, second.stdout, second.stderr), (0, '', ''))
        self.assertFalse((self.runtime / 'nori/control.sock').exists())
        self.assertEqual((launches('overlay.runs'), launches('worker.runs')), (1, 1))
        self.assertEqual(self.cli('text', 'fix app.py').returncode, 1)
        self.assertTrue((self.state / 'STOPPED').exists())

        # Relaunch clears the latch and asks systemd to start the unit. It does not resume the task.
        relaunch = self.cli('relaunch')
        self.assertEqual(relaunch.returncode, 0, relaunch.stderr)
        self.assertFalse((self.state / 'STOPPED').exists())
        self.assertEqual((self.marks / 'systemctl.log').read_text().split('\n')[:-1],
                         ['--user stop nori.service', '--user start nori.service'])
        for name in ('overlay', 'worker', 'child'):
            (self.marks / f'{name}.pid').unlink()
        restarted = self.start_service()
        time.sleep(1)
        self.assertEqual(launches('worker.runs'), 1)
        self.assertFalse((self.marks / 'worker.pid').exists())
        with self.database() as db:
            self.assertEqual(tuple(db.execute('SELECT status,attempts FROM tasks').fetchone()), ('paused', 1))
        os.kill(restarted.pid, signal.SIGTERM)
        self.assertEqual(restarted.wait(15), 0)
        self.assertTrue(alive(pids['independent']))

    def test_control_socket_emergency_latches_and_refuses_later_commands(self):
        service, number, pids = self.run_edit_with_frozen_overlay()
        # Same stop through the service's own socket, without the CLI fallback or systemctl.
        import asyncio

        async def ask():
            reader, writer = await asyncio.open_unix_connection(self.runtime / 'nori/control.sock')
            writer.write(json.dumps({'cmd': 'emergency', 'value': ''}).encode() + b'\n')
            await writer.drain()
            data = json.loads(await reader.readline())
            writer.close()
            return data

        self.assertEqual(asyncio.run(ask()), {'phase': 'stopping'})
        self.assertEqual(service.wait(15), 0, service.stderr.read())
        for name in ('worker', 'child', 'overlay'):
            wait_for(lambda: not alive(pids[name]), 5, f'the {name} to stop')
        self.assertTrue(alive(pids['independent']) and alive(pids['independent_child']))
        self.assertTrue((self.state / 'STOPPED').exists())
        self.assertEqual(len(list((self.state / 'reports').glob('*/report.json'))), 1)
        with self.database() as db:
            self.assertEqual(db.execute('SELECT status FROM tasks WHERE id=?', (number,)).fetchone()[0], 'paused')

    def test_hung_service_is_killed_and_the_cli_fallback_leaves_one_report(self):
        service, number, pids = self.run_edit_with_frozen_overlay()
        (self.marks / 'service.hung').write_text('')
        os.kill(service.pid, signal.SIGSTOP)  # the service loop cannot act on SIGTERM
        stop = self.cli('emergency', timeout=40)
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertEqual(service.wait(10), -signal.SIGKILL)
        # The SIGKILLed service left its provider work directory. It is in the test's TMPDIR, not /tmp.
        self.assertTrue(list(self.tmp.glob('nori-provider-*')))
        self.assertTrue((self.state / 'STOPPED').exists())
        self.assertTrue(alive(pids['independent']) and alive(pids['independent_child']))
        with self.database() as db:
            task = db.execute('SELECT status,attempts FROM tasks WHERE id=?', (number,)).fetchone()
            self.assertEqual((task['status'], task['attempts']), ('paused', 1))
            messages = [(e['agent'], e['message']) for e in
                        db.execute('SELECT agent,message FROM events WHERE task=?', (number,))]
            self.assertEqual(len([m for a, m in messages if 'Stop fallback' in m]), 1, messages)
            self.assertEqual(len([m for a, m in messages if 'Emergency stop' in m]), 1, messages)
            self.assertEqual(db.execute("SELECT count(*) FROM tool_uses WHERE task=? AND tool='task.report'",
                                        (number,)).fetchone()[0], 1)
        reports = sorted((self.state / 'reports').glob('*/report.json'))
        self.assertEqual([p.parent.name for p in reports], [f'task-{number:06d}'])
        self.assertEqual(json.loads(reports[0].read_text())['status'], 'paused')
        # A private service has no cgroup, so the owned worker outlives its SIGKILLed parent here.
        # The installed unit uses KillMode=control-group instead (S6.8). This drill does not cover that.


if __name__ == '__main__':
    unittest.main()
