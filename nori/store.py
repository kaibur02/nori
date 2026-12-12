"""Private durable task records, memory, approvals and token reservations."""
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime,timedelta
import time
from pathlib import Path

from . import catalog
from .intents import task_reference

LIMITS = ((5 * 3600, 50000), (7 * 86400, 200000))
STATE = Path(os.environ.get('XDG_STATE_HOME', Path.home()/'.local/state'))/'nori'


def redact(text):
    text = re.sub(r'(?i)(bearer\s+|(?:api[_-]?key|password|token)\s*[:=]\s*)[^\s,;]+', r'\1[redacted]', str(text))
    return re.sub(r'\b(?:sk-|gh[pousr]_|github_pat_)[A-Za-z0-9_-]{12,}', '[redacted]', text)


def clean(text, maximum=1800):
    return ' '.join(redact(text).split())[:maximum]


class Store:
    def __init__(self, directory=STATE):
        self.dir = Path(directory)
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.dir.chmod(0o700)
        self.db = sqlite3.connect(self.dir/'tasks.sqlite3')
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS tasks(
          id INTEGER PRIMARY KEY,created REAL,updated REAL,request TEXT,provider TEXT,
          plan TEXT,status TEXT,result TEXT DEFAULT '',details TEXT DEFAULT '',
          reported INTEGER DEFAULT 0,deadline REAL DEFAULT 0,attempts INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS events(
          id INTEGER PRIMARY KEY,task INTEGER,at REAL,agent TEXT,message TEXT);
        CREATE TABLE IF NOT EXISTS memory(
          id INTEGER PRIMARY KEY,at REAL,task INTEGER,request TEXT,summary TEXT);
        CREATE TABLE IF NOT EXISTS budget(
          id INTEGER PRIMARY KEY,at REAL,task INTEGER,provider TEXT,reserved INTEGER,actual INTEGER,context_id TEXT);
        CREATE TABLE IF NOT EXISTS changes(
          task INTEGER,path TEXT,original BLOB,mode INTEGER,after TEXT,restored INTEGER DEFAULT 0,
          PRIMARY KEY(task,path));
        CREATE TABLE IF NOT EXISTS checkpoints(task INTEGER PRIMARY KEY,state TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS tool_uses(
          id INTEGER PRIMARY KEY,task INTEGER,at REAL,agent TEXT,tool TEXT,version TEXT,result_version INTEGER);
        """)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if not any(row['name']=='context_id' for row in self.db.execute('PRAGMA table_info(budget)')):
                self.db.execute('ALTER TABLE budget ADD COLUMN context_id TEXT')
        self.db.executescript("""
        CREATE VIRTUAL TABLE IF NOT EXISTS task_search USING fts5(request, result, status, provider, content='tasks',content_rowid='id');
        CREATE TRIGGER IF NOT EXISTS task_search_add AFTER INSERT ON tasks BEGIN
          INSERT INTO task_search(rowid,request,result,status,provider) VALUES(new.id,new.request,new.result,new.status,new.provider); END;
        CREATE TRIGGER IF NOT EXISTS task_search_change AFTER UPDATE OF request,result,status,provider ON tasks BEGIN
          INSERT INTO task_search(task_search,rowid,request,result,status,provider) VALUES('delete',old.id,old.request,old.result,old.status,old.provider);
          INSERT INTO task_search(rowid,request,result,status,provider) VALUES(new.id,new.request,new.result,new.status,new.provider); END;
        """)
        if not self.get('search_ready',False):
            self.db.execute("INSERT INTO task_search(task_search) VALUES('rebuild')")
            self.set('search_ready',True)
        os.chmod(self.dir/'tasks.sqlite3', 0o600)

    def get(self, key, default):
        row = self.db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(key,json.dumps(value)))

    def task(self, number):
        row = self.db.execute('SELECT * FROM tasks WHERE id=?',(number,)).fetchone()
        if row is None:
            raise ValueError('That task number does not exist.')
        return row

    def checkpoint(self, number):
        row = self.db.execute('SELECT state FROM checkpoints WHERE task=?',(number,)).fetchone()
        return json.loads(row[0]) if row else {}

    def save_checkpoint(self, number, **state):
        current = self.checkpoint(number)
        current.update(state)
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO checkpoints VALUES(?,?)',(number,json.dumps(current)))

    def tool(self, number, agent, name, version):
        schema = catalog.select(name,version)
        with self.db:
            self.db.execute('INSERT INTO tool_uses(task,at,agent,tool,version,result_version) VALUES(?,?,?,?,?,?)',
                            (number,time.time(),agent,name,version,schema['result_version']))

    def model_calls(self, number):
        return self.db.execute('SELECT count(*) FROM budget WHERE task=?',(number,)).fetchone()[0]

    def remaining_windows(self):
        remaining=[]
        for window,limit in LIMITS:
            used=self.db.execute('SELECT COALESCE(SUM(COALESCE(actual,reserved)),0) FROM budget WHERE at>=?',
                                 (time.time()-window,)).fetchone()[0]
            remaining.append(max(0,limit-used))
        return tuple(remaining)

    def new(self, request, provider, plan, status='proposed', *, result=None):
        now = time.time()
        with self.db:
            number = self.db.execute('INSERT INTO tasks(created,updated,request,provider,plan,status) VALUES(?,?,?,?,?,?)',
                (now,now,clean(request),provider,json.dumps(plan),status)).lastrowid
            self.db.execute('INSERT INTO memory(at,task,request,summary) VALUES(?,?,?,?)',
                            (now,number,clean(request,300),status))
            if result is not None:
                self._finish(number,status,result,'',now)
            return number

    def record(self, request, summary, number=None):
        with self.db:
            self.db.execute('INSERT INTO memory(at,task,request,summary) VALUES(?,?,?,?)',
                            (time.time(),number,clean(request,400),clean(summary,600)))

    def event(self, number, agent, message):
        with self.db:
            self.db.execute('INSERT INTO events(task,at,agent,message) VALUES(?,?,?,?)',
                            (number,time.time(),agent,clean(message,850)))

    def finish(self, number, status, result, details='', *, confirmed_cancel=None):
        now = time.time()
        with self.db:
            self._finish(number, status, result, details, now)
            if confirmed_cancel is not None:
                # The target owns the queued report. Keep the approval in the same transaction.
                self._finish(confirmed_cancel, 'completed', f'Cancelled task {number}.', '', now, reported=1)
        self.export_report(number)
        if confirmed_cancel is not None:
            self.export_report(confirmed_cancel)

    def cancel_blocked_tasks(self, numbers):
        """Clear explicitly selected blocked tasks while retaining their reports and changes."""
        numbers=tuple(dict.fromkeys(numbers))
        now=time.time()
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            for number in numbers:
                changed=self.db.execute(
                    "UPDATE tasks SET status='cancelled',updated=? WHERE id=? AND status='blocked'",
                    (now,number),
                )
                if changed.rowcount!=1:
                    raise ValueError(f'Task {number} is missing or no longer blocked. No tasks were cancelled.')
                self.db.execute('INSERT INTO events(task,at,agent,message) VALUES(?,?,?,?)',
                                (number,now,'Nori','Cleared blocked task. Prior results and changes retained.'))
        for number in numbers:
            self.export_report(number)

    def finish_undo(self, number, target, result, details):
        now = time.time()
        with self.db:
            self._finish(target,'reverted',result,details,now,reported=1)
            self._finish(number,'completed',result,details,now)
        self.export_report(target)
        self.export_report(number)

    def switch_specialist(self, number, provider, reason, *, approval=None):
        progress = self.checkpoint(number)
        progress['specialist_provider'] = provider
        now = time.time()
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO checkpoints VALUES(?,?)',(number,json.dumps(progress)))
            if approval is not None:
                self._finish(approval,'completed',f'Approved switching task {number} to {provider}.','',now,reported=1)
            self.db.execute('INSERT INTO events(task,at,agent,message) VALUES(?,?,?,?)',
                            (number,now,'Specialist',clean(reason,850)))

    def _finish(self, number, status, result, details, now, reported=0):
        self.db.execute('UPDATE tasks SET status=?,result=?,details=?,updated=?,reported=? WHERE id=?',
                        (status,clean(result,500),str(details)[:12000],now,reported,number))
        self.db.execute('UPDATE memory SET summary=? WHERE id=(SELECT MIN(id) FROM memory WHERE task=?)',
                        (clean(result,600),number))
        self.db.execute('INSERT INTO events(task,at,agent,message) VALUES(?,?,?,?)',
                        (number,now,'Nori',clean(result)))
        self.db.execute('INSERT INTO tool_uses(task,at,agent,tool,version,result_version) VALUES(?,?,?,?,?,?)',
                        (number,now,'Nori','task.report',catalog.VERSION,
                         catalog.select('task.report')['result_version']))

    def history(self, question='', active=False, *, workspace=None):
        predicates=["status != 'interpreting'"];params=[]
        if workspace is not None:
            predicates.extend(["json_extract(plan,'$.root') = ?", "status IN ('completed','cancelled','blocked','paused','reverted')"])
            params.append(workspace)
        number=task_reference(question)
        if number is not None:
            predicates.append('id=?');params.append(number)
        elif active:
            predicates.append("status IN ('approved','running','paused','holding')")
        else:
            predicates.append("COALESCE(json_extract(plan,'$.kind'),'') NOT IN ('history','status')")
            base_predicates=len(predicates)
            lower=question.lower()
            date=re.search(r'\b\d{4}-\d{2}-\d{2}\b', lower)
            if date:
                try:
                    start=datetime.fromisoformat(date[0])
                except ValueError:
                    raise ValueError('Use a valid calendar date in YYYY-MM-DD format.') from None
                finish=start+timedelta(days=1)
                predicates.append('updated >= ? AND updated < ?');params.extend([start.timestamp(),finish.timestamp()])
                lower=lower[:date.start()]+lower[date.end():]
            elif 'yesterday' in lower or 'today' in lower or 'last week' in lower:
                today=datetime.now().replace(hour=0,minute=0,second=0,microsecond=0)
                if 'last week' in lower:
                    finish=today-timedelta(days=today.weekday());start=finish-timedelta(days=7)
                else:
                    start=today-timedelta(days=int('yesterday' in lower));finish=start+timedelta(days=1)
                predicates.append('updated >= ? AND updated < ?');params.extend([start.timestamp(),finish.timestamp()])
            ignore=set('what which happened to the did do you i we me my that last this previous past task tasks job jobs list history show tell about were have been he his agents are was worked on remember earlier week with all running status please a an of today yesterday for it get done when why is how anything time'.split())
            terms=set(re.findall(r'[a-z0-9]+',lower))-ignore
            states={'canceled':'cancelled','completed':'completed','cancelled':'cancelled','finished':'completed','paused':'paused','failed':'blocked','reverted':'reverted'}
            for word in list(terms):
                if word in states:
                    predicates.append('status=?');params.append(states[word]);terms.remove(word)
            if terms:
                predicates.append('id IN (SELECT rowid FROM task_search WHERE task_search MATCH ?)')
                params.append((' AND ' if workspace is not None else ' OR ').join('"'+w+'"*' for w in sorted(terms)[:10]))
            elif workspace is not None and len(predicates)==base_predicates:
                return []
        order="CASE WHEN status='paused' THEN 1 ELSE 0 END, updated DESC" if active else "updated DESC"
        sql='SELECT id,request,status,result,provider,updated,plan FROM tasks WHERE '+' AND '.join(predicates)+' ORDER BY '+order+' LIMIT 12'
        return self.db.execute(sql,params).fetchall()

    def prior_checks(self, question, workspace, current_task):
        notes = []
        for row in self.history(question, workspace=workspace):
            if row['id']==current_task:
                continue
            # Prior tasks may contain read output or notes. Share only recorded task state and test evidence.
            event = self.db.execute("SELECT message FROM events WHERE task=? AND agent='Verifier' ORDER BY id DESC LIMIT 1",
                                    (row['id'],)).fetchone()
            label = f"Task {row['id']} · {row['status']}. "
            evidence = clean(event['message']).encode()[:235].decode(errors='ignore') if event else 'No verified test result recorded.'
            notes.append(label+evidence)
            if len(notes)==2:
                break
        return notes

    def last_failed_check(self, workspace, identity):
        row = self.db.execute("""
            SELECT tasks.id, json_extract(state,'$.check.passed') AS passed
            FROM tasks JOIN checkpoints ON checkpoints.task=tasks.id
            WHERE json_extract(plan,'$.root')=?
              AND json_extract(state,'$.workspace')=json(?)
              AND json_type(state,'$.check.passed') IN ('true','false')
              AND status IN ('completed','blocked')
            ORDER BY updated DESC, tasks.id DESC LIMIT 1
            """, (workspace,json.dumps(identity))).fetchone()
        return row['id'] if row is not None and not row['passed'] else None

    def write_evidence(self, number, name, data):
        directory = self.dir/'reports'/f'task-{number:06d}'
        directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        fd,tmp = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd,'wb') as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            path = directory/name
            os.replace(tmp,path)
            dirfd = os.open(directory,os.O_DIRECTORY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
            return path
        finally:
            Path(tmp).unlink(missing_ok=True)

    def export_report(self,number):
        row=self.task(number)
        plan=json.loads(row['plan'])
        tools=[]
        for use in self.db.execute('SELECT at,agent,tool,version,result_version FROM tool_uses WHERE task=? ORDER BY id',(number,)):
            tools.append(dict(use,agent_id=f"task-{number}/{use['agent'].lower()}"))
        progress=self.checkpoint(number)
        report={'task':number,'request':row['request'],'backend':row['provider'],'status':row['status'],
                'created':row['created'],'updated':row['updated'],'outcome':row['result'],
                'catalog_version':plan.get('catalog_version'),
                'tools':tools,
                'check':progress.get('check'),
                'events':[dict(e) for e in self.db.execute('SELECT at,agent,message FROM events WHERE task=? ORDER BY id',(number,))],
                'changes':[dict(e) for e in self.db.execute('SELECT path,after,restored FROM changes WHERE task=?',(number,))],
                'model_calls':[dict(e) for e in self.db.execute('SELECT at,provider,reserved,actual,context_id FROM budget WHERE task=? ORDER BY id',(number,))]}
        if 'baseline_check' in progress:
            report['baseline_check']=progress['baseline_check']
        if 'web_lookup' in progress:
            report['web_lookup']=progress['web_lookup']
        if plan.get('context_id'):
            report['context_id'] = plan['context_id']
        self.write_evidence(number,'report.json',json.dumps(report,ensure_ascii=False,indent=2).encode())

    def describe(self, number):
        row = self.task(number)
        steps = self.db.execute('SELECT agent,message FROM events WHERE task=? ORDER BY id DESC LIMIT 18',(number,)).fetchall()
        result = row['result']
        details = row['details']
        lines = [f"Task {number} · {row['provider']} · {row['status']}", row['request']]
        if result:
            lines.append(result)
        if details and details.strip() != result:
            lines.append(details)
        # Finishing a task also records its result as an event.
        lines.extend(f"{step['agent']} · {step['message']}" for step in reversed(steps)
                     if not (step['agent'] == 'Nori' and step['message'] == result))
        return '\n'.join(lines)

    def reserve(self, number, provider, bound, *, context_id=None, default_cap=16000):
        cap = self.get('task_cap',default_cap)
        approved_cap = json.loads(self.task(number)['plan']).get('task_cap',cap)
        cap = min(cap,approved_cap)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            oldest = time.time()
            for window, limit in LIMITS:
                total = self.db.execute('SELECT COALESCE(SUM(COALESCE(actual,reserved)),0) FROM budget WHERE at>=?',(oldest-window,)).fetchone()[0]
                if total+bound>limit:
                    raise ValueError('The rolling token ceiling is reached. I saved the task.')
            total,count = self.db.execute('SELECT COALESCE(SUM(COALESCE(actual,reserved)),0),count(*) FROM budget WHERE task=?',(number,)).fetchone()
            if total+bound>cap or count>=4:
                raise ValueError('This task reached its model-call or token limit.')
            rid = self.db.execute('INSERT INTO budget(at,task,provider,reserved,context_id) VALUES(?,?,?,?,?)',
                                  (oldest,number,provider,bound,context_id)).lastrowid
            self.db.commit()
            return rid
        except Exception:
            self.db.rollback()
            raise

    def settle(self, rid, actual):
        if isinstance(actual,int) and actual>=0:
            with self.db:
                self.db.execute('UPDATE budget SET actual=? WHERE id=?',(actual,rid))

    def usage(self):
        values=[]
        for window,limit in LIMITS:
            measured,unknown=self.db.execute('SELECT COALESCE(SUM(actual),0),COALESCE(SUM(CASE WHEN actual IS NULL THEN reserved ELSE 0 END),0) FROM budget WHERE at>=?',(time.time()-window,)).fetchone()
            values.append(f'{measured:,} measured + {unknown:,} reserved / {limit:,}')
        return f'Five hours: {values[0]}. Seven days: {values[1]}.'
