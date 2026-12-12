"""Nori's private local control socket and its independent emergency-stop command."""
import argparse
import asyncio
import contextlib
import fcntl
import json
import logging
import os
from pathlib import Path
import signal
import socket
import stat
import struct
import subprocess
import sys
import time

from .store import STATE, Store
from . import desk_check

ROOT=Path(__file__).resolve().parent.parent
RUNTIME=Path(os.environ.get('XDG_RUNTIME_DIR',f'/run/user/{os.getuid()}'))/'nori'
SOCKET=RUNTIME/'control.sock'
LATCH=STATE/'STOPPED'


def sync_dir(folder):
    fd=os.open(folder,os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def latch():
    STATE.mkdir(mode=0o700,parents=True,exist_ok=True)
    with LATCH.open('w') as f:
        f.write(f'{time.time():.0f}\n'); f.flush(); os.fsync(f.fileno())
    sync_dir(STATE)


def systemctl(*args):
    return subprocess.run(['systemctl','--user',*args],timeout=12,check=False).returncode


def pause_unfinished(message,statuses,note):
    # Runs while no service is alive. A task left in flight by a stop is paused, never resumed by recover().
    db=Store()
    try:
        slots=','.join('?'*len(statuses))
        for row in db.db.execute(f"SELECT id,plan FROM tasks WHERE status IN ({slots})",statuses).fetchall():
            actor='Specialist' if json.loads(row['plan']).get('kind') in ('edit','review') else 'Nori'
            db.event(row['id'],actor,note)
            db.finish(row['id'],'paused',message)
    finally: db.db.close()


def emergency():
    # This command lives outside nori.service's cgroup. It works if the GUI or its loop is hung.
    latch()
    rc=systemctl('stop','nori.service')
    pause_unfinished('Emergency stop. Any in-flight operation needs verification before resuming.',
                     ('approved','running','holding','proposed','interpreting'),
                     'Stop fallback: no clean exit acknowledgement. Review the journal for verified changes.')
    print('Nori is stopped. Use nori relaunch to start it again.' if not rc else 'Stop latched. Check nori.service for its final process state.')
    return rc


async def send(cmd,value,issued):
    r,w=await asyncio.wait_for(asyncio.open_unix_connection(SOCKET),3)
    try:
        w.write(json.dumps({'cmd':cmd,'value':value,'issued':issued}).encode()+b'\n')
        await w.drain()
        data=await asyncio.wait_for(r.readline(),50)
        result=json.loads(data)
        if 'error' in result: raise ValueError(result['error'])
        return result
    finally:
        w.close();await w.wait_closed()


async def serve():
    from . import modelcheck
    from .providers import discard_prepared, infer, prepare, quota
    from .supervisor import Supervisor
    from .voice import Voice
    if LATCH.exists(): return
    if os.environ.get('NORI_REQUIRE_WAYLAND') == '1':
        display = os.environ.get('WAYLAND_DISPLAY')
        if not display:
            raise RuntimeError('WAYLAND_DISPLAY is missing from the service environment.')
        display_socket = RUNTIME.parent / display
        try:
            is_socket = stat.S_ISSOCK(display_socket.stat().st_mode)
        except FileNotFoundError:
            is_socket = False
        if not is_socket:
            raise RuntimeError(f'Wayland display socket is unavailable: {display_socket}')
    os.umask(0o077)
    RUNTIME.mkdir(mode=0o700,parents=True,exist_ok=True)
    service_lock=open(RUNTIME/'instance.lock','w')
    fcntl.flock(service_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    Voice.cleanup_stale_audio()
    SOCKET.unlink(missing_ok=True)
    db=Store()
    done=asyncio.Event()
    loop=asyncio.get_running_loop()
    for sig in (signal.SIGTERM,signal.SIGINT):
        loop.add_signal_handler(sig,done.set)
    ui=None
    ui_update=asyncio.Event()
    latest_event={}
    last_edge=0
    def emit(event):
        nonlocal latest_event
        latest_event=event
        ui_update.set()
    async def write_ui():
        while not done.is_set():
            await ui_update.wait()
            ui_update.clear()
            event=latest_event
            ui.stdin.write(json.dumps(event).encode()+b'\n')
            await ui.stdin.drain()
            if event.get('receipt'):
                desk_check.trace('receipt-sent',receipt=event['receipt'])
    core=Supervisor(db,emit,Voice(),infer,quota,prepare=prepare,models=modelcheck)
    async def startup_model_check():
        # Best effort and in the background: a failed check never delays startup or F9.
        # NORI_MODEL_CHECK=0 turns it off (the tests use that so they stay offline).
        if os.environ.get('NORI_MODEL_CHECK')=='0': return
        try: await core.run_model_check('always')
        except Exception as exc: logging.getLogger(__name__).warning('Model check at start failed: %s',type(exc).__name__)
    async def warm_voice():
        # Load the speech models in the background so the first reply does not pay for it.
        try: await asyncio.to_thread(core.voice.preload)
        except Exception as exc: logging.getLogger(__name__).warning('Speech model preload failed: %s',type(exc).__name__)
    # Get the current login state before presenting any pending report.
    def logind_state():
        session=subprocess.check_output(['loginctl','show-user',str(os.getuid()),'-p','Display','--value'],text=True,timeout=2).strip()
        output=subprocess.check_output(['loginctl','show-session',session,'-p','LockedHint','-p','Active'],text=True,timeout=2)
        return 'LockedHint=yes' in output or 'Active=no' in output,session
    try: core.locked,session=await asyncio.to_thread(logind_state)
    except (OSError,subprocess.SubprocessError): core.locked,session=True,''
    async def change_lock(locked):
        if locked==core.locked: return
        desk_check.trace('lock',locked=locked)
        if locked:
            emit(dict(phase='locked'))
            core.locked=True
            await core.abort_capture()
            await core.cancel_foreground()
            if core.speech: core.speech.cancel()
            await core.voice.close()
        else:
            core.locked=False
            core.deliver_saved()
    async def watch_lock():
        # logind exports an inexpensive signal monitor. Only query loginctl on state transitions.
        nonlocal session
        while not done.is_set():
            proc=None
            try:
                locked,session=await asyncio.to_thread(logind_state)
                await change_lock(locked)
                encoded=''.join(c if c.isalpha() or (i and c.isdigit()) else '_'+format(ord(c),'02x') for i,c in enumerate(session))
                proc=await asyncio.create_subprocess_exec('gdbus','monitor','--system','--dest','org.freedesktop.login1','--object-path',
                    '/org/freedesktop/login1/session/'+encoded,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
                while line:=await proc.stdout.readline():
                    if b'.Lock ' in line: await change_lock(True)
                    elif b'.Unlock ' in line or b'PropertiesChanged' in line:
                        locked,_=await asyncio.to_thread(logind_state);await change_lock(locked)
            except (OSError,subprocess.SubprocessError):
                await change_lock(True)
            finally:
                if proc and proc.returncode is None: proc.terminate();await proc.wait()
            await asyncio.sleep(2)
    async def deliver():
        while not done.is_set():
            await asyncio.sleep(3)
            await core.expire_pending()
            if not core.foreground or core.foreground.done():
                core.deliver_saved()
    async def handle(event,*,from_ui=False):
        nonlocal last_edge
        cmd=event.get('cmd');value=event.get('value','')
        if not isinstance(cmd,str) or not isinstance(value,str) or len(value)>4500: raise ValueError('Invalid command.')
        if cmd=='emergency':
            latch();done.set();return {'phase':'stopping'}
        if LATCH.exists(): done.set();raise ValueError('Emergency stop is latched.')
        if cmd in ('proposal-shown','voice-ready','desk-cue') and not from_ui:
            raise ValueError('Only the overlay can acknowledge an approval card.')
        if cmd=='desk-cue':
            if value.isascii() and value.isdecimal() and len(value)<=20:
                desk_check.trace('cue',trial=int(value))
            return {}
        if cmd=='seen' and from_ui and core.outstanding_receipt and value==core.outstanding_receipt[0]:
            result=await core.dispatch(cmd,value)
            desk_check.trace('receipt-seen',receipt=value)
            return result
        if cmd in ('press','release'):
            issued=event.get('issued')
            now=time.monotonic_ns()
            if type(issued) is not int or not last_edge<issued<=now:
                return core.event
            last_edge=issued
            if cmd=='press' and now-issued>2_000_000_000:
                return core.event
            desk_check.trace('key-'+cmd,edge=issued,locked=core.locked)
            return await core.dispatch(cmd,value,issued=issued)
        return await core.dispatch(cmd,value)
    async def client(reader,writer):
        try:
            sock=writer.get_extra_info('socket')
            _,uid,_=struct.unpack('3i',sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if uid!=os.getuid(): raise ValueError('Wrong local user.')
            request=json.loads(await asyncio.wait_for(reader.readline(),3))
            result=await handle(request)
        except Exception as exc: result={'error':str(exc)[:250]}
        try:
            writer.write(json.dumps(result).encode()+b'\n');await writer.drain()
        except (ConnectionError,OSError): pass
        finally: writer.close()
    async def run_ui():
        nonlocal ui
        exe=os.environ.get('NORI_UI',str(ROOT/'bin/build-ui'))
        ui=await asyncio.create_subprocess_exec(exe,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE)
        core.recover()
        writer=asyncio.create_task(write_ui())
        try:
            while line:=await ui.stdout.readline():
                try: await handle(json.loads(line),from_ui=True)
                except (ValueError,OSError) as exc: core.display('paused',str(exc))
            if not done.is_set():
                try:
                    status = await asyncio.wait_for(ui.wait(), 1)
                except TimeoutError as exc:
                    raise RuntimeError('The overlay closed its output while still running.') from exc
                if not done.is_set():
                    raise RuntimeError(f'The overlay exited unexpectedly (status {status}).')
        finally:
            writer.cancel()
            with contextlib.suppress(asyncio.CancelledError,ConnectionError): await writer
            if not done.is_set(): done.set()
    server=await asyncio.start_unix_server(client,path=SOCKET,limit=20000)
    os.chmod(SOCKET,0o600)
    warm=asyncio.create_task(warm_voice())
    model_check=asyncio.create_task(startup_model_check())
    gui=asyncio.create_task(run_ui());locks=asyncio.create_task(watch_lock());outbox=asyncio.create_task(deliver())
    gui.add_done_callback(lambda _:done.set())
    try:
        await done.wait()
    finally:
        server.close();await server.wait_closed()
        discard_prepared()
        model_check.cancel()
        with contextlib.suppress(asyncio.CancelledError): await model_check
        await core.close(LATCH.exists())
        outbox.cancel()
        with contextlib.suppress(asyncio.CancelledError): await outbox
        locks.cancel()
        with contextlib.suppress(asyncio.CancelledError): await locks
        if ui and ui.returncode is None:
            with contextlib.suppress(ProcessLookupError): ui.terminate()
            try: await asyncio.wait_for(ui.wait(),1)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError): ui.kill()
                await ui.wait()
        try:
            await gui
        finally:
            SOCKET.unlink(missing_ok=True)
            db.db.close();service_lock.close()


def check_models(flags):
    """The script path: no model inference, only read-only catalog requests. Exit 0 all ok, 1 a model is
    missing or no longer free, 2 nothing is gone but some models cannot be verified."""
    from . import modelcheck
    options={'--all','--json','--notify','--remind'}
    if set(flags)-options: raise ValueError('Use nori check-models [--all] [--json] [--notify] [--remind].')
    notify='always' if '--remind' in flags else 'changed' if '--notify' in flags else 'never'
    result=asyncio.run(modelcheck.run(STATE,all_presets='--all' in flags,notify=notify))
    print(json.dumps(result,ensure_ascii=False,indent=1) if '--json' in flags else modelcheck.table(result))
    # Tell a running Nori so it can show the card. A refused connection just means it is not running.
    announce=bool(result['problems']) and (result['new_problems'] or notify=='always')
    try: asyncio.run(send('models-refresh','announce' if announce else '',time.monotonic_ns()))
    except (OSError,ValueError,TimeoutError,asyncio.TimeoutError): pass
    return result['exit_code']


def main():
    issued=time.monotonic_ns()
    os.umask(0o077)
    parser=argparse.ArgumentParser(description='Nori desktop companion',
        epilog='model-pair [opencode|claude|codex [companion|specialist MODEL]] shows or sets the model pair, or replaces one verified model. '
               'web-models [quick|research MODEL] shows or sets the lookup tier models (only verified names, or default). '
               'check-models [--all] [--json] [--notify] [--remind] checks that every configured model is still listed (and free). It never switches a model. '
               'stage-reboot-report saves a local test report for delivery at the next service start. '
               'desk-check saves evidence for the physical desktop checks.')
    commands='practice serve press release text approve cancel-proposal dismiss provider model-pair web-models check-models workspace usage history status state mute corner cap rollover reversible-only panel emergency relaunch report review-reports stage-reboot-report desk-check tools'.split()
    parser.add_argument('command',nargs='?',default='panel',choices=commands)
    parser.add_argument('value',nargs='*')
    argv=sys.argv[1:]
    # An approval token can begin with '-'. Everything after the command is a value, never an option.
    if len(argv)>1 and argv[0] in commands and argv[1]!='--': argv.insert(1,'--')
    args=parser.parse_args(argv);value=' '.join(args.value)
    try:
        if args.command=='practice':
            from .practice import practice
            asyncio.run(practice())
            return 0
        if args.command=='serve': asyncio.run(serve());return 0
        if args.command=='emergency': return emergency()
        if args.command=='check-models':
            return check_models(args.value)
        if args.command=='desk-check':
            asyncio.run(desk_check.collect(value or 'save',send))
            return 0
        if args.command=='relaunch':
            if LATCH.exists():
                # A power loss can land after the latch was written but before the service paused its task.
                # The user stopped that work, so relaunching Nori must not let recover() restart it.
                pause_unfinished('Emergency stop. Any in-flight operation needs verification before resuming.',
                                 ('approved','running','holding'),
                                 'Relaunch: the stop was latched before Nori could pause this task. Review the recorded changes before continuing.')
                LATCH.unlink();sync_dir(STATE)
            return systemctl('start','nori.service')
        if args.command=='report':
            db=Store();print(db.describe(int(value)));return 0
        if args.command=='review-reports':
            from .report_review import review_reports
            if len(args.value)>1:
                raise ValueError('Use nori review-reports [REPORTS_DIRECTORY].')
            directory=Path(args.value[0]).expanduser() if args.value else STATE/'reports'
            print(json.dumps(review_reports(directory),ensure_ascii=False,indent=2))
            return 0
        if args.command=='tools':
            from . import catalog
            if args.value[:1]==['show']:
                if len(args.value)!=2:
                    raise ValueError('Use nori tools show TOOL_ID.')
                result=catalog.select(args.value[1])
            else:
                result=catalog.search(value) if value else catalog.summaries()
            print(json.dumps(result,ensure_ascii=False,indent=2))
            return 0
        result=asyncio.run(send(args.command,value,issued))
        if args.command not in ('press','release','dismiss','panel'): print(json.dumps(result,ensure_ascii=False))
        return 0
    except (ValueError,OSError,TimeoutError,RuntimeError) as exc:
        print('Nori:',str(exc) or 'request timed out',file=sys.stderr);return 1


if __name__=='__main__':
    raise SystemExit(main())
