"""Take the private Nori from session.sh through a real session while frames are captured.

Every reply comes from the model pair you have chosen; every approval approves a real proposal.
docs/media/real-session.gif was made this way, with the Claude pair, then cropped and captioned.

    tools/record-demo/session.sh start
    tools/record-demo/session.sh cli model-pair claude      # or opencode, codex
    python3 tools/record-demo/drive.py /tmp/nori-demo/frames
    tools/record-demo/session.sh stop
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SESSION = str(HERE / 'session.sh')
DEMO = Path(os.environ.get('NORI_DEMO_DIR', '/tmp/nori-demo'))
frames = Path(sys.argv[1] if len(sys.argv) > 1 else DEMO / 'frames')
marks = []


def cli(*args):
    return subprocess.run([SESSION, 'cli', *args], capture_output=True, text=True, timeout=60).stdout


def state():
    try:
        return json.loads(cli('state'))
    except ValueError:
        return {}


def mark(what):
    n = len(list(frames.glob('*.jpg')))
    marks.append((n, what))
    print(f'frame {n}: {what}', flush=True)


def ask(text, want=('report',), timeout=120):
    before = state().get('receipt')
    mark(f'ask: {text}')
    cli('text', text)
    end = time.time() + timeout
    while time.time() < end:
        s = state()
        if s.get('phase') in want and (s.get('phase') == 'confirm' or s.get('receipt') != before):
            mark(f"{s.get('phase')}: {s.get('text')}")
            return s
        time.sleep(0.4)
    mark('timeout')
    return state()


def approve_if_asked(s, wait):
    if s.get('phase') == 'confirm':
        mark('approve')
        cli('approve', s['proposal'])
        time.sleep(wait)


shoot = subprocess.Popen([SESSION, 'shoot', str(frames)])
time.sleep(2)
ask('Hi Nori! How are you today?'); time.sleep(5)
ask('What can you do?'); time.sleep(7)
s = ask('Open the calculator', want=('confirm', 'report')); time.sleep(3)
approve_if_asked(s, 6)
s = ask('Take a note: pick up oat milk on the way home', want=('confirm', 'report')); time.sleep(3)
approve_if_asked(s, 5)
ask("What's the weather in Lisbon today?"); time.sleep(7)
mark('end')
(DEMO / 'stop-shoot').touch()
shoot.wait()
(frames / 'marks.json').write_text(json.dumps(marks, indent=1))
