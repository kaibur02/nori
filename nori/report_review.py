"""Review saved task evidence locally without opening the task ledger."""

import json
import os
import re
import stat
from collections import defaultdict

REPORT_LIMIT = 100
MAX_REPORT_BYTES = 256 * 1024
EVIDENCE_LIMIT = 3
HIGH_TOKEN_COUNT = 4000

FINDINGS = {
    'failed_check': (
        'Saved checks failed.',
        'Add a pre-edit check to distinguish existing failures from edit regressions.',
        'Run the same failing fixture before and after a known-good edit and verify both results are retained.',
    ),
    'repeated_failure': (
        'Multiple tasks ended with the same blocked outcome.',
        'Turn the shared failure into a preflight check with a specific recovery message.',
        'Reproduce the outcome on the affected routes and verify the message appears before dispatch.',
    ),
    'repeated_handoff': (
        'A completed task recorded another specialist start after its last model reservation.',
        'Use a distinct event and overlay message for verification-only recovery.',
        'Resume after a verified write and check for one specialist start, one reservation and a verification-resume event.',
    ),
    'high_model_usage': (
        f'A model call used at least {HIGH_TOKEN_COUNT:,} measured tokens.',
        'Inspect the selected context and measure whether a smaller input can accomplish the same task.',
        'Repeat the fixture with a shorter input and compare measured tokens and verified outcomes.',
    ),
    'over_reservation': (
        'A model call exceeded its reservation, reducing the reliability of budget estimates.',
        'Compare the adapter’s usage fields with the reservation calculation for that route.',
        'Repeat the same request and verify the actual count is covered or the overage is reported.',
    ),
    'missing_usage': (
        'A finished task has a model reservation without a measured count.',
        'Record why usage is unavailable and keep the reservation charged until reconciled.',
        'Interrupt a fixture provider after reservation and verify the task reports unresolved usage.',
    ),
    'unreadable_report': (
        'A task directory has no usable report, so its result cannot be reviewed.',
        'Check report export and retain the ability to regenerate a missing or malformed report.',
        'Remove a report from a disposable copy and verify the export recovery recreates the correct task ID.',
    ),
    'missing_report_seal': (
        'A catalog-versioned report has no recorded report-seal tool use.',
        'Verify the report-seal event is saved alongside the terminal result.',
        'Finish a fixture task and verify its exported report cites the seal for the same task.',
    ),
}


def read_report(root, name, task):
    directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open('report.json', flags, dir_fd=directory), 'rb') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_REPORT_BYTES:
                raise ValueError('Invalid report file.')
            data = source.read(MAX_REPORT_BYTES + 1)
            if len(data) > MAX_REPORT_BYTES:
                raise ValueError('Report is too large.')
            report = json.loads(data)
        if not isinstance(report, dict) or type(report.get('task')) is not int or report['task'] != task:
            raise ValueError('Report task ID does not match its directory.')
        for key in ('events', 'model_calls', 'tools'):
            entries = report.get(key, [])
            if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
                raise ValueError('Malformed report evidence.')
        return report
    finally:
        os.close(directory)


def saved_observations(report):
    check = report.get('check')
    events = report.get('events', [])
    calls = report.get('model_calls', [])
    if isinstance(check, dict) and check.get('passed') is False:
        verifier = next((i for i in reversed(range(len(events))) if events[i].get('agent') == 'Verifier'), None)
        refs = ['#/check/passed']
        if verifier is not None:
            refs.append(f'#/events/{verifier}')
        yield 'failed_check', refs

    starts = [i for i, event in enumerate(events) if event.get('agent') == 'Specialist'
              and re.match(r'^Started (edit|review) with ', str(event.get('message', '')))]
    if report.get('status') == 'completed' and len(starts) > 1 and calls:
        last_start = events[starts[-1]].get('at')
        last_call = calls[-1].get('at')
        if type(last_start) in (int, float) and type(last_call) in (int, float) and last_start > last_call:
            yield 'repeated_handoff', [f'#/events/{starts[0]}', f'#/events/{starts[-1]}',
                                       f'#/model_calls/{len(calls) - 1}']

    for index, call in enumerate(calls):
        actual, reserved = call.get('actual'), call.get('reserved')
        refs = [f'#/model_calls/{index}']
        if type(actual) is int and actual >= HIGH_TOKEN_COUNT:
            response = next((i for i, event in enumerate(events)
                             if str(event.get('message', '')).endswith(f'response; {actual} tokens.')), None)
            yield 'high_model_usage', refs if response is None else refs + [f'#/events/{response}']
        if type(actual) is int and type(reserved) is int and actual > reserved:
            yield 'over_reservation', refs
        if actual is None and type(reserved) is int:
            yield 'missing_usage', refs

    if report.get('catalog_version') and not any(tool.get('tool') == 'task.report' for tool in report.get('tools', [])):
        refs = ['#/catalog_version']
        if 'tools' in report:
            refs.append('#/tools')
        yield 'missing_report_seal', refs


def review_reports(directory):
    """Group evidence from bounded report snapshots and cite representative JSON pointers."""
    observations = defaultdict(dict)
    blocked = defaultdict(dict)
    reviewed = []
    root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with os.scandir(root) as entries:
            tasks = sorted(((int(entry.name[5:]), entry.name) for entry in entries
                            if re.fullmatch(r'task-(?:[0-9]{6}|[1-9][0-9]{6,18})', entry.name)
                            and entry.is_dir(follow_symlinks=False)), reverse=True)
        for task, name in tasks[:REPORT_LIMIT]:
            path = f'{name}/report.json'
            try:
                report = read_report(root, name, task)
            except (OSError, ValueError, RecursionError):
                observations['unreadable_report'][task] = [f'{name}/']
                continue
            reviewed.append(task)
            outcome = report.get('outcome')
            if report.get('status') == 'blocked' and isinstance(outcome, str) and outcome:
                refs = [f'{path}#/outcome']
                events = report.get('events', [])
                receipt = next((i for i in reversed(range(len(events))) if events[i].get('agent') == 'Nori'
                                and str(events[i].get('message', '')).startswith(outcome)), None)
                if receipt is not None:
                    refs.append(f'{path}#/events/{receipt}')
                blocked[outcome][task] = refs
            for rule, refs in saved_observations(report):
                observations[rule].setdefault(task, [path + ref for ref in refs])
    finally:
        os.close(root)

    groups = [(rule, observations[rule]) for rule in FINDINGS if observations[rule]]
    groups.extend(('repeated_failure', evidence) for evidence in blocked.values() if len(evidence) > 1)
    findings = []
    for rule, evidence in groups:
        impact, proposed_change, verification = FINDINGS[rule]
        task_ids = sorted(evidence)
        findings.append({'finding': rule, 'frequency': len(task_ids), 'task_ids': task_ids,
                         'impact': impact, 'proposed_change': proposed_change, 'verification': verification,
                         'evidence': [{'task': task, 'references': evidence[task]} for task in task_ids[:EVIDENCE_LIMIT]]})
    return {
        'reports_reviewed': sorted(reviewed),
        'older_directories_skipped': max(0, len(tasks) - REPORT_LIMIT),
        'findings': findings,
        'evidence_limits': [
            'Saved reports cannot establish whether a task directory or delivery acknowledgment is missing.',
            'Saved reports cannot establish whether a specialist should have been called when no handoff was recorded.',
            'JSON pointers refer to saved report fields. Frequency counts matching tasks in this review.',
        ],
    }
