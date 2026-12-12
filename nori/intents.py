"""A small local command catalog handles frequent requests without buying a model turn."""
import os
from pathlib import Path
import re
from .capabilities import relative
from . import desktop_actions
from . import userconfig

DESKTOP_KINDS = {"launch","volume","open_folder","fullscreen","media"}

WORD_NUMBERS = dict(zip(
    'zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split(),
    range(20),
))
TENS = dict(zip('twenty thirty forty fifty sixty seventy eighty ninety'.split(),range(20,100,10)))
_SEP = r'[ -]+'
_UNIT = '|'.join(list(WORD_NUMBERS)[1:10])
_SMALL = rf"(?:(?:{'|'.join(TENS)})(?:{_SEP}(?:{_UNIT}))?|{'|'.join(WORD_NUMBERS)})"
_HUNDREDS = rf"(?:(?:{_UNIT}){_SEP}hundred(?:(?:{_SEP}and)?{_SEP}{_SMALL})?|{_SMALL})"
_SPOKEN_NUMBER = rf"(?:{_HUNDREDS}{_SEP}thousand(?:(?:{_SEP}and)?{_SEP}{_HUNDREDS})?|{_HUNDREDS})"
_NUMBER = rf"(?:[0-9]{{1,18}}|{_SPOKEN_NUMBER})"
BACKEND_NAME = r'codex|opencode|open code|claude(?: code)?'
FILE_EXTENSIONS = r'py|cpp|h|js|ts|qml|css|html|md|txt|json|toml|yaml|yml|csv'
FILE_SUFFIX = rf'\.(?:{FILE_EXTENSIONS})'
# Keep quoted names intact and preserve the prefix of an explicit outside path.
FILE = re.compile(
    r'(?<![\w./~\\-])(?:'
    rf"""(?P<quote>["'\x60])(?P<quoted>[^"'\x60\r\n]+{FILE_SUFFIX})(?P=quote)"""
    rf'|(?P<bare>(?:(?:/|\.\./|~/|[A-Za-z]:)[\w./~\\ ()-]+|[\w./~\\-]+){FILE_SUFFIX})'
    r'(?![\w/~\\-]|\.[\w./~\\-]))',
    re.I,
)


def _spoken_value(text):
    thousands = group = 0
    for word in re.split(_SEP,text.lower()):
        if word == 'thousand':
            thousands,group=group*1000,0
        elif word == 'hundred':
            group*=100
        else:
            group+=WORD_NUMBERS.get(word,TENS.get(word,0))
    return thousands+group


def task_number(text):
    text=text.strip()
    if not re.fullmatch(_NUMBER,text,re.I):
        return None
    return int(text) if text.isascii() and text.isdigit() else _spoken_value(text)


def task_reference(text):
    match=re.search(rf'\b(?:task|job)\s*#?\s*({_NUMBER})\b',text,re.I)
    return task_number(match[1]) if match else None


def filename_words(text):
    return re.sub(rf'\b{_SPOKEN_NUMBER}\b',lambda m: str(_spoken_value(m[0])),text.casefold())


def read_request(text):
    """Recognize an explicit filename or a reference to a recently mentioned file."""
    command=re.match(r'^(?:please\s+)?(?:(?:can|could|would) you\s+)?(?:read|show|open)\s+(.+)$',text,re.I)
    contents=re.search(r'\bwhat does (?:it|that (?:text )?file) say\b|\bwhat(?: is|’s|\x27s) (?:in|inside)\b',text,re.I)
    if not (command or contents):
        return None
    target=command[1] if command else text
    # Repair the extension before extracting a path so the normal scope validation still runs.
    normalized=re.sub(rf'(?:\s+dot\s+|\.\s+)({FILE_EXTENSIONS})(?!\w)',r'.\1',target,flags=re.I)
    if command and re.search(FILE_SUFFIX+r'["\x27\x60]?$',normalized,re.I):
        name=re.sub(r'^(?:(?:me|that|this|the)\s+)+','',normalized,flags=re.I).strip('"\x27\x60')
        return {'kind':'read','paths':[name],'resolved':normalized!=target}
    files=[m['quoted'] or m['bare'] for m in FILE.finditer(normalized)]
    if files:
        return {'kind':'read','paths':files[:1],'resolved':normalized!=target}
    if re.search(r'\b(?:(?:that|this|the)\s+(?:text\s+)?file|text file)\b',target,re.I) or target.lower()=='it':
        return {'kind':'read','reference':target}
    return None


def backend_name(text):
    return text.lower().replace('claude code','claude').replace('open code','opencode')


def split_fallback(text):
    match = re.fullmatch(rf'(.+);\s*fallback to ({BACKEND_NAME})[.!?]?',text,re.I | re.S)
    return (match[1].strip(),backend_name(match[2])) if match else (text,None)


def local(text):
    t = text.strip().rstrip('.!?').strip()
    lower = t.lower()
    def action(kind, **kwargs): return dict(kind=kind,**kwargs)
    desktop=desktop_actions.parse(t)
    if desktop: return desktop
    if ' '.join(lower.replace(',',' ').split()) in ('hello','hey','hi','hi nori','hey nori','hello nori','are you there'):
        return action('chat',reply='I’m here. What would you like to do?')
    if lower in ('help','what can you do','show tools','list tools'):
        return action('help')
    if re.fullmatch(r'(?:(?:show|check) )?reversible[ -]only(?: mode)?',lower):
        return action('reversible_only',value='')
    m=re.fullmatch(r'(?:turn )?reversible[ -]only(?: mode)? (on|off)',lower) or re.fullmatch(
        r'turn (on|off) reversible[ -]only(?: mode)?',lower)
    if m: return action('reversible_only',value=m[1])
    m=re.fullmatch(rf'(?:please )?switch (?:task|job) #?\s*({_NUMBER}) to ({BACKEND_NAME})',lower)
    if m: return action('control',verb='switch',number=task_number(m[1]),value=backend_name(m[2]))
    m=re.fullmatch(rf'(?:use|set|switch(?: to)?)\s+(?:(?:my |the )?(?:default )?(?:companion|provider|backend) (?:to )?)?({BACKEND_NAME})(?: as (?:my |the )?default)?',lower)
    if m: return action('provider',value=backend_name(m[1]))
    m=re.fullmatch(r'(?:use workspace|set workspace(?: to)?|switch workspace to)\s+(.+)',t,re.I)
    if m: return action('workspace',value=m[1])
    m=re.match(r'^(?:please )?(?:create|write|make|save|take|add) (?:a |an |the )?(?:new )?note\b[\s,:-]*(.*)$',text.strip(),re.I | re.S)
    if m:
        content=re.sub(r'^(?:that says|saying|with the text|to say)\s+','',m[1],flags=re.I).strip()
        return action('note',content=content) if content.strip('.!?') else action('note_prompt')
    m=re.fullmatch(rf'(?:please )?(pause|cancel|stop|continue|resume|undo|revert)\b(?:\s+(?:the|my|this|running|last|previous|current))*\s*(?:(?:task|job)\s*)?(?:#?\s*({_NUMBER}))?',lower)
    if m:
        verb={'stop':'cancel','resume':'continue','revert':'undo'}.get(m[1],m[1])
        return action('control',verb=verb,number=task_number(m[2]) if m[2] else None)
    named=re.match(r'^(?:please )?(pause|cancel|stop|continue|resume|undo|revert) (.{2,160})$',t,re.I)
    if named:
        verb={'stop':'cancel','resume':'continue','revert':'undo'}.get(named[1].lower(),named[1].lower())
        return action('control',verb=verb,number=None,query=named[2])
    # Explicit web requests should reach the companion even when they mention a price or a file name.
    if re.search(r'\b(?:search|check|look up|find|compare)\b.*\b(?:online|(?:the\s+)?web|(?:the\s+)?internet)\b',lower):
        return None
    if re.search(r'\b(usage|quota|weekly limit|five.hour limit|how many tokens.*used)\b',lower): return action('usage')
    if re.search(r'\b(cost|estimate|how expensive|how many tokens would)\b',lower): return action('quote')
    if re.search(r'\b(running tasks|active tasks|tasks.*running|what.s running|what is running|working on|background tasks|how many (?:tasks|jobs)(?: do you have| have you got))\b',lower):
        return action('status')
    read=read_request(t)
    if read: return read
    if task_reference(t) is not None: return action('history',query=t)
    if re.search(r'\b(history|remember|past tasks|past jobs|last task|previous task|last week|earlier|cancelled tasks|completed tasks|what happened|what did you|task #?\d+|task details)\b',lower):
        return action('history',query=t)
    if re.search(r'\b(list|show|what)\b.*\b(files|contents)\b',lower): return action('list')
    if re.fullmatch(r'(?:please )?(?:run|check) (?:the |my )?(?:python |unit |project )?(?:tests|test suite)',lower):
        return action('check')
    files=[match['quoted'] or match['bare'] for match in FILE.finditer(t)]
    if files:
        if re.match(r'^(?:please )?(?:read|show|open)\b',lower): return action('read',paths=files[:1])
        if re.search(r'\b(fix|edit|update|change|rewrite|implement|add|create|write|replace)\b',lower): return action('edit',paths=files[:8])
        if re.search(r'\b(review|summari[sz]e|explain|inspect|analyse|analyze)\b',lower): return action('review',paths=files[:8])
    if re.search(r'\b(fix|debug|review|inspect|analyse|analyze|summari[sz]e)\b.*\b(project|workspace|test|tests|code)\b',lower):
        return action('edit' if re.search(r'\b(fix|debug)\b',lower) else 'review',paths=[])
    return None


def workspace_path(value):
    path=Path(os.path.expanduser(value))
    if not path.is_absolute(): path=userconfig.projects_dir()/path
    path=path.resolve(strict=True)
    if not path.is_dir() or path==Path.home() or path==Path('/') or any(p.startswith('.') for p in path.parts):
        raise ValueError('Choose a specific visible project folder.')
    roots=[Path.home(),userconfig.projects_dir()]
    roots.extend((Path.home()/d).resolve() for d in ('Documents','Downloads','Desktop') if (Path.home()/d).is_dir())
    if not any(path.is_relative_to(base) and path!=base for base in roots):
        raise ValueError('Choose a folder inside your home or your Projects directory.')
    return str(path)


def validate(plan):
    kind=plan.get('kind')
    if kind=='web_lookup':
        question=plan.get('question')
        tier=plan.get('tier')
        if isinstance(question,str) and 0<len(question.strip().encode())<=1000 and tier in ('quick','research'):
            return {'kind':kind,'question':question.strip(),'tier':tier}
        raise ValueError('The lookup needs a short question and a quick or research tier.')
    if kind in DESKTOP_KINDS:
        desktop_actions.describe(plan)
        key={'launch':'app','volume':'percent','open_folder':'folder','media':'action','fullscreen':'action'}[kind]
        return {'kind':kind,key:plan[key]}
    if kind=='note' and isinstance(plan.get('content'),str) and 0<len(plan['content'])<=3500: return {'kind':kind,'content':plan['content']}
    if kind in ('read','edit','review'):
        names=plan.get('paths',[])
        if not isinstance(names,list) or len(names)>8 or (kind=='read' and len(names)!=1): raise ValueError('Please name the text file.')
        return {'kind':kind,'paths':[relative(name) for name in names]}
    if kind in ('list','check','help','status','history','quote','usage'): return {'kind':kind}
    if kind=='chat' and isinstance(plan.get('reply'),str): return {'kind':kind,'reply':plan['reply']}
    raise ValueError('I couldn’t match that request to an available tool. Say “list tools” for examples.')


def confirmation(plan):
    kind=plan['kind']
    folder=Path(plan.get('root','')).name
    files=', '.join(plan.get('paths',[])) or 'up to eight project text files'
    if kind=='note': return f'Create {plan["file"]} in {folder} with “{plan["content"][:105]}”?'
    if kind=='list': return f'List the files in {folder}?'
    if kind=='read': return f'Read {files} in {folder} and show its contents here?'
    if kind in ('edit','review'):
        verb='edit and verify' if kind=='edit' else 'review'
        text = f'May my {plan["provider"]} specialist {verb} {files} in {folder}?'
        if plan.get('fallback'):
            text += f' Allow {plan["fallback"]} to receive the same files if {plan["provider"]} fails?'
        return text
    if kind=='check':
        if failed := plan.get('previous_failed_check'):
            return (f'Tests last failed in task {failed}. Open that report and fix the failing code or test. '
                    f'Approve to rerun the Python tests in {folder}.')
        return f'Run the Python tests in an isolated copy of {folder}’s filesystem view?'
    if kind in DESKTOP_KINDS: return desktop_actions.describe(plan)
    if kind=='workspace': return f'Use {plan["value"]} for future tasks? Nori will start a fresh conversation context.'
    if kind=='provider': return f'Switch your default companion to {plan["value"]}? Nori will start a fresh conversation context.'
    if kind=='control':
        if plan['verb']=='switch':
            return f'Switch task {plan["number"]} to {plan["value"]}? It can receive the approved files under the same task budget.'
        return f'{plan["verb"].capitalize()} task {plan["number"]}?'
    raise ValueError('The action has no confirmation description.')
