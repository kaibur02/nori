"""Computer actions owned by the supervisor. Provider replies never become shell commands."""
import asyncio
import ast
import ctypes
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import tempfile

from .catalog import CHECK_OUTPUT, CHECK_TIMEOUT

EXTENSIONS = {'.py','.cpp','.h','.js','.ts','.qml','.css','.html','.md','.txt','.json','.toml','.yaml','.yml','.csv'}
MAX_FILE = 64000
MAX_FILES = 8
RENAME_NOREPLACE = 1
_renameat2 = getattr(ctypes.CDLL(None,use_errno=True),'renameat2',None)
if _renameat2 is not None:
    _renameat2.argtypes = [ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
    _renameat2.restype = ctypes.c_int


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else 'absent'


def stamp(data, mode):
    return [digest(data), mode]


def relative(name):
    p = PurePosixPath(name)
    if not p.parts or p.is_absolute() or len(p.parts)>12 or any(x.startswith('.') or not re.fullmatch(r'[\w ()+,.@-]{1,120}',x) for x in p.parts):
        raise ValueError('Use a visible file inside the selected workspace.')
    if p.suffix.lower() not in EXTENSIONS or re.search(r'(?i)(credentials|password|secret|api[-_]?key|auth\.json|private[-_]?key)',str(p)):
        raise ValueError('Choose a supported project text file without credentials.')
    return str(p)


class Workspace:
    """Directory descriptors keep every file operation beneath its approved parent."""
    def __init__(self, root):
        self.root = Path(root)
        self.fd = os.open(self.root, os.O_DIRECTORY|os.O_NOFOLLOW)

    def close(self):
        os.close(self.fd)

    def identity(self):
        info = os.fstat(self.fd)
        return [info.st_dev, info.st_ino]

    def parent(self, name):
        parts = Path(relative(name)).parts
        fd = os.dup(self.fd)
        try:
            for item in parts[:-1]:
                child = os.open(item,os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
                os.close(fd)
                fd=child
            return fd,parts[-1]
        except BaseException:
            os.close(fd)
            raise

    def read(self, name):
        fd,leaf=self.parent(name)
        try:
            return self.read_at(fd,leaf)
        finally:
            os.close(fd)

    @staticmethod
    def read_at(fd, leaf):
        try:
            f=os.open(leaf,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        except FileNotFoundError:
            return None,0o600
        with os.fdopen(f,'rb') as handle:
            st=os.fstat(f)
            if not stat.S_ISREG(st.st_mode) or st.st_size>MAX_FILE or st.st_nlink!=1 or os.listxattr(f):
                raise ValueError('This file needs a different backup method.')
            data=handle.read(MAX_FILE+1)
            if len(data)>MAX_FILE:
                raise ValueError('The file is too large.')
            data.decode('utf-8')
            return data,stat.S_IMODE(st.st_mode)

    def stamp(self, name):
        return stamp(*self.read(name))

    def replace(self,name,expected,data,mode):
        fd,leaf=self.parent(name)
        tmp='.nori-'+os.urandom(10).hex()
        try:
            if stamp(*self.read_at(fd,leaf))!=expected:
                raise ValueError(f'{name} changed since the checkpoint. I preserved it.')
            if data is None:
                os.unlink(leaf,dir_fd=fd)
            else:
                f=os.open(tmp,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600,dir_fd=fd)
                with os.fdopen(f,'wb') as handle:
                    handle.write(data)
                    handle.flush()
                    os.fchmod(f,mode)
                    os.fsync(f)
                if expected[0]=='absent':
                    if _renameat2 is None:
                        raise ValueError('Atomic file creation is unavailable on this platform.')
                    if _renameat2(fd,os.fsencode(tmp),fd,os.fsencode(leaf),RENAME_NOREPLACE):
                        error=ctypes.get_errno()
                        raise OSError(error,os.strerror(error),name)
                else:
                    if stamp(*self.read_at(fd,leaf))!=expected:
                        raise ValueError(f'{name} changed during the operation.')
                    os.replace(tmp,leaf,src_dir_fd=fd,dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            try: os.unlink(tmp,dir_fd=fd)
            except FileNotFoundError: pass
            os.close(fd)

    def files(self):
        result=[]
        ignored={'node_modules','build','dist','vendor','__pycache__','target'}
        walked=0
        for base,dirs,names in os.walk(self.root,followlinks=False):
            walked+=1
            if walked>160: break
            dirs[:]=sorted(d for d in dirs if not d.startswith('.') and d not in ignored and not (Path(base)/d).is_symlink())[:32]
            for name in sorted(names):
                path=Path(base)/name
                try: rel=relative(str(path.relative_to(self.root)))
                except ValueError: continue
                if not path.is_symlink(): result.append(rel)
                if len(result)>=100: return result
        return result


def validate_edits(edits, checkpoint):
    if not edits or len(edits)>MAX_FILES: raise ValueError('No valid bounded edits were supplied.')
    validated={}
    for name,text in edits.items():
        name=relative(name)
        if name not in checkpoint or name in validated or not isinstance(text,str):
            raise ValueError('The worker requested a file outside its scope.')
        data=text.encode()
        if len(data)>MAX_FILE: raise ValueError('The proposed edit exceeds the file limit.')
        if name.endswith('.py'): ast.parse(text)
        if name.endswith('.json'): json.loads(text)
        validated[name]=text
    return validated


def commit_edits(store, number, ws, edits, checkpoint):
    changes=[]
    for name,text in edits.items():
        data=text.encode()
        before,mode=ws.read(name)
        if stamp(before,mode)!=checkpoint[name]:
            raise ValueError(f'{name} changed while I was working. I preserved it.')
        if before!=data: changes.append((name,before,data,mode))
    # Persist the entire inverse before the first side effect.
    with store.db:
        for name,before,data,mode in changes:
            store.db.execute('INSERT INTO changes(task,path,original,mode,after) VALUES(?,?,?,?,?)',
                             (number,name,before,mode,digest(data)))
    for name,before,data,mode in changes:
        ws.replace(name,stamp(before,mode),data,mode)
        if ws.stamp(name)!=stamp(data,mode): raise ValueError(f'I could not verify {name}.')
        store.event(number,'Nori',f'Wrote and verified {name}.')
    return [c[0] for c in changes]


def change_rows(store, number):
    return store.db.execute('SELECT * FROM changes WHERE task=? ORDER BY rowid DESC',(number,)).fetchall()


def change_state(ws, row):
    try:
        current = ws.stamp(row['path'])
    except (OSError, ValueError):
        return 'conflict'
    if current==stamp(row['original'],row['mode']):
        return 'starting state'
    if row['restored']!=1 and current==[row['after'],row['mode']]:
        return 'task change'
    return 'conflict'


def verified_writes(store, number, ws):
    rows = change_rows(store,number)
    for row in rows:
        if row['restored'] or change_state(ws,row)!='task change':
            raise ValueError(f"{row['path']} differs from the recorded write. Review or undo the checkpoint.")
    return [row['path'] for row in reversed(rows)]


def undo(store, number, ws, *, recovery_task):
    rows = change_rows(store,number)
    if not rows:
        raise ValueError('This task has no reversible file changes.')
    for index,row in enumerate(rows,1):
        if change_state(ws,row)=='conflict':
            recovery = ''
            if row['original'] is not None:
                copy = store.write_evidence(recovery_task,f'recovery-{index}-{Path(row["path"]).name}',row['original'])
                recovery = f' Private checkpoint copy: {copy}'
            raise ValueError(f"{row['path']} was edited later or cannot be verified. Its current version and checkpoint are preserved."+recovery)
    for row in rows:
        path = row['path']
        if change_state(ws,row)=='task change':
            with store.db:
                store.db.execute('UPDATE changes SET restored=-1 WHERE task=? AND path=?',(number,path))
            ws.replace(path,[row['after'],row['mode']],row['original'],row['mode'])
        if ws.stamp(path)!=stamp(row['original'],row['mode']):
            raise ValueError(f'Could not verify restoration of {path}.')
        with store.db:
            store.db.execute('UPDATE changes SET restored=1 WHERE task=? AND path=?',(number,path))
    for row in rows:
        if ws.stamp(row['path'])!=stamp(row['original'],row['mode']):
            raise ValueError(f'{row["path"]} changed during restoration.')
    return 'Verified the starting contents and permissions of '+', '.join(r['path'] for r in rows)+'.'


async def run_checks(ws):
    """A disposable, networkless test environment, with no home, session bus or host mounts."""
    try:
        start = 'tests' if stat.S_ISDIR(os.stat('tests',dir_fd=ws.fd).st_mode) else '.'
    except FileNotFoundError:
        start = '.'
    args=['/usr/bin/bwrap','--unshare-all','--unshare-user','--disable-userns','--cap-drop','ALL','--die-with-parent','--new-session','--clearenv',
          '--ro-bind','/usr','/usr','--symlink','usr/bin','/bin','--symlink','usr/lib','/lib',
          '--symlink','usr/lib','/lib64','--proc','/proc','--dev','/dev','--tmpfs','/tmp',
          '--ro-bind-fd',str(ws.fd),'/project','--chdir','/project','--setenv','HOME','/tmp',
          '--setenv','PATH','/usr/bin','/usr/bin/prlimit','--as=805306368','--nproc=48','--cpu=15','--fsize=2097152','--','/usr/bin/python','-B','-m','unittest','discover',
          '-s',start]
    with tempfile.TemporaryFile() as out:
        p=await asyncio.create_subprocess_exec(*args,stdout=out,stderr=asyncio.subprocess.STDOUT,
                                               pass_fds=(ws.fd,),start_new_session=True)
        try: await asyncio.wait_for(p.wait(), CHECK_TIMEOUT)
        finally:
            if p.returncode is None:
                try: os.killpg(p.pid,signal.SIGKILL)
                except ProcessLookupError: pass
                await p.wait()
        out.seek(0,2); size=out.tell(); out.seek(max(0,size-CHECK_OUTPUT))
        detail=out.read().decode(errors='replace')
        ok=p.returncode==0 and bool(re.search(r'Ran [1-9]\d* tests? in', detail))
        return ok,detail


async def command(*args):
    p=await asyncio.create_subprocess_exec(*args,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
    try:
        out,err=await asyncio.wait_for(p.communicate(),8)
    finally:
        if p.returncode is None: p.kill(); await p.wait()
    if p.returncode: raise ValueError('The desktop command failed: '+err.decode(errors='replace')[:160])
    return out.decode(errors='replace').strip()
