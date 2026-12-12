"""Opt-in evidence for physical desktop checks. Audio and transcripts stay out of the bundle."""

import asyncio
import contextlib
from contextvars import ContextVar
from datetime import datetime
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

from .store import STATE, redact

MARKER = STATE / 'desk-check' / 'current'
PREFIX = 'NORI_DESK '
GREETING = 'Hi Nori'
playback_trial = ContextVar('desk_check_playback_trial', default=None)


def enabled():
    return MARKER.is_file()


def trace(event, **fields):
    if enabled():
        print(PREFIX + json.dumps({'event': event, 'ns': time.monotonic_ns(), **fields}),
              file=sys.stderr, flush=True)


def run_command(*args, timeout=5, redact_output=True):
    try:
        result = subprocess.run(args, capture_output=True, text=True, errors='replace', timeout=timeout)
        output = redact(result.stdout) if redact_output else result.stdout
        return {'exit': result.returncode, 'output': output, 'error': redact(result.stderr)}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'error': str(exc)}


def journal_since(started):
    result = run_command('journalctl', '--user', '-u', 'nori.service', '--since',
                         f'@{int(started)}', '--no-pager', '-o', 'json', '-n', '1500',
                         redact_output=False)
    rows = []
    for line in result.get('output', '').splitlines():
        with contextlib.suppress(ValueError, KeyError):
            row = json.loads(line)
            if isinstance(row.get('MESSAGE'), str):
                row['MESSAGE'] = redact(row['MESSAGE'])
            rows.append({key: row[key] for key in
                         ('__CURSOR', '__REALTIME_TIMESTAMP', '_BOOT_ID', '_SYSTEMD_INVOCATION_ID',
                          'MESSAGE') if key in row})
    error = result.get('error') or ('Journal query failed' if result.get('exit') else '')
    if len(rows) == 1500:
        error += ' Journal query reached its line limit.'
    return rows, error.strip()


def summarize(rows, staged_task):
    trials = {}
    receipts = []
    for row in rows:
        message = row.get('MESSAGE', '')
        if not isinstance(message, str) or not message.startswith(PREFIX):
            continue
        try:
            event = json.loads(message[len(PREFIX):])
        except ValueError:
            continue
        boot = row.get('_BOOT_ID')
        invocation = row.get('_SYSTEMD_INVOCATION_ID')
        kind = event['event']
        if kind.startswith('receipt-') and str(staged_task) in event['receipt'].split(','):
            receipts.append({'boot': boot, 'invocation': invocation, **event})
        if 'trial' in event:
            key = (boot, invocation, event['trial'])
            trials.setdefault(key, {})[kind] = event

    groups = {}
    for (boot, invocation, press), events in trials.items():
        release = events.get('release', {})
        words = events.get('recognition', {})
        if release.get('gesture') != 'hold':
            continue
        cue = events.get('cue', {}).get('ns')
        player = events.get('speech-player', {}).get('started') if words.get('greeting') else None
        groups.setdefault((boot, invocation), []).append({
            'press_ns': press,
            'recognized_greeting': words.get('greeting', False),
            'press_to_qt_frame_ack_ms': (cue - press) / 1e6 if cue is not None else None,
            'release_to_player_spawn_ms': (player - release['edge']) / 1e6 if player is not None else None,
        })

    timings = []
    for (boot, invocation), samples in groups.items():
        samples.sort(key=lambda sample: sample['press_ns'])
        warm = samples[1:]
        p95 = {}
        for metric in ('press_to_qt_frame_ack_ms', 'release_to_player_spawn_ms'):
            values = sorted(sample[metric] for sample in warm if sample[metric] is not None)
            p95[metric] = {'samples': len(values),
                           'ms': round(values[math.ceil(.95 * len(values)) - 1], 3) if values else None}
        timings.append({'boot': boot, 'invocation': invocation, 'first_trial': samples[0],
                        'warm_trials': warm, 'warm_p95': p95})
    return {'timings': timings, 'staged_report_receipts': receipts}


def ledger_snapshot(started):
    path = STATE / 'tasks.sqlite3'
    try:
        with contextlib.closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute('''SELECT id, created, updated, status, reported, attempts,
                                        json_extract(plan, '$.kind') AS kind,
                                        (SELECT count(*) FROM changes WHERE task=tasks.id) AS writes
                                 FROM tasks WHERE created >= ? ORDER BY id''', (started,))
            return [dict(row) for row in rows]
    except sqlite3.Error as exc:
        return {'error': str(exc)}


def atomic_json(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.write('\n')
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


async def request(send, command):
    return await asyncio.wait_for(send(command, '', time.monotonic_ns()), 3)


async def snapshot(bundle, send, action):
    try:
        state = await request(send, 'state')
        state = {key: state.get(key) for key in ('phase', 'receipt', 'listening', 'transcribing', 'task',
                                                 'muted', 'locked')}
        state['proposal_open'] = state['phase'] == 'confirm'
    except (OSError, ValueError, TimeoutError) as exc:
        state = {'error': str(exc) or 'Request timed out'}
    bundle['snapshots'].append({
        'action': action, 'time': datetime.now().astimezone().isoformat(timespec='seconds'),
        'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip().replace('-', ''),
        'latch': (STATE / 'STOPPED').exists(),
        'unit': run_command('systemctl', '--user', 'show', 'nori.service',
                            '-p', 'ActiveState,SubState,NRestarts,MainPID,InvocationID,ConditionResult'),
        'default_mic': run_command('pactl', 'get-default-source'),
        'mic_sources': run_command('pactl', 'list', 'short', 'sources'),
        'state': state, 'tasks': ledger_snapshot(bundle['started']),
    })
    rows, error = journal_since(bundle['started'])
    journal = {row['__CURSOR']: row for row in bundle['journal']}
    journal.update((row['__CURSOR'], row) for row in rows if '__CURSOR' in row)
    bundle['journal'] = sorted(journal.values(), key=lambda row: int(row['__REALTIME_TIMESTAMP']))
    if error:
        bundle['snapshots'][-1]['journal_error'] = error
    bundle['summary'] = summarize(bundle['journal'], bundle.get('staged_task'))


async def play_comparison():
    from .voice import Voice
    phrase = 'Ready when you are. I saved your note. The report is ready to review.'
    with tempfile.TemporaryDirectory(prefix='nori-desk-voices-') as directory:
        wav = str(Path(directory) / 'flite.wav')
        print('Voice 1 · Flite', flush=True)
        for cmd in (('flite', '-voice', 'kal16', '-t', phrase, wav), ('pw-play', wav)):
            result = await asyncio.to_thread(run_command, *cmd, timeout=20)
            if result.get('exit') != 0:
                raise ValueError(result.get('error') or 'Flite playback failed.')
        await asyncio.sleep(.7)
        print('Voice 2 · Piper', flush=True)
        voice = Voice()
        try:
            await voice.speak(phrase)
        finally:
            await voice.close()


async def collect(action, send):
    actions = ('start', 'save', 'voices', 'stage-reboot', 'demo-job', 'wait-stop', 'finish')
    if action not in actions:
        raise ValueError('Use nori desk-check [' + '|'.join(actions) + '].')
    if action == 'start':
        if enabled():
            raise ValueError('A desk check is already open. Run nori desk-check save to get its file.')
        MARKER.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        started = time.time()
        with tempfile.NamedTemporaryFile(prefix='desk-check-', suffix='.json', dir=MARKER.parent,
                                         delete=False) as out:
            path = Path(out.name)
        bundle = {'started': started, 'snapshots': [], 'journal': []}
        atomic_json(path, bundle)
        atomic_json(MARKER, path.name)
    else:
        if not enabled():
            raise ValueError('Run nori desk-check start first.')
        path = MARKER.parent / json.loads(MARKER.read_text())
        bundle = json.loads(path.read_text())

    if action in ('stage-reboot', 'demo-job'):
        command = 'stage-reboot-report' if action == 'stage-reboot' else 'desk-demo-job'
        result = await request(send, command)
        bundle['staged_task' if action == 'stage-reboot' else 'demo_task'] = result['task']
        print(f'Test task {result["task"]}.', flush=True)
    elif action == 'voices':
        await play_comparison()

    if action == 'wait-stop' and not (STATE / 'STOPPED').is_file():
        raise ValueError('The stop latch is missing. Save this result with nori desk-check save.')
    await snapshot(bundle, send, action)
    atomic_json(path, bundle)
    if action == 'wait-stop':
        print(f'Saved {path}')
        print('Checking again in 45 seconds…', flush=True)
        await asyncio.sleep(45)
        # Keep snapshots saved by any other command during the wait.
        bundle = json.loads(path.read_text())
        await snapshot(bundle, send, 'after-45-seconds')
        atomic_json(path, bundle)
    if action == 'finish':
        MARKER.unlink()
    print(f'Saved {path}')
