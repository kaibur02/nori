import hashlib
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from nori.cli import main


class ReportReviewTest(unittest.TestCase):
    def test_offline_review_cites_reports_and_leaves_sources_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / 'tasks.sqlite3').write_text('review must never open this ledger')
            reports = state / 'reports'

            def report_file(task):
                folder = reports / f'task-{task:06d}'
                folder.mkdir(parents=True)
                return folder / 'report.json'

            for task in (1, 2):
                report_file(task).write_text(json.dumps({
                    'task': task, 'status': 'blocked', 'outcome': 'Fixture check failed.',
                    'catalog_version': '1.0.0', 'tools': [{'tool': 'task.report'}],
                    'check': {'passed': False},
                    'events': [{'agent': 'Verifier', 'message': 'Failure log with private fixture text.'}],
                }))
            report_file(3).write_text(json.dumps({
                'task': 3, 'status': 'completed', 'catalog_version': '1.0.0',
                'events': [{'agent': 'Specialist', 'message': 'Started edit with codex.', 'at': at} for at in (1, 3)],
                'model_calls': [{'at': 2, 'actual': 4100, 'reserved': 4000}],
            }))
            report_file(4).symlink_to(reports / 'task-000003' / 'report.json')
            report_file(5).write_text('{')

            def snapshot():
                return {str(path.relative_to(state)): (path.stat().st_mtime_ns, path.stat().st_mode,
                        hashlib.sha256(path.read_bytes()).hexdigest()) for path in state.rglob('*') if path.is_file()}

            before = snapshot()
            stdout = StringIO()
            with (patch('sys.argv', ['nori', 'review-reports', str(reports)]), redirect_stdout(stdout),
                  patch('nori.cli.Store', side_effect=AssertionError('ledger opened')),
                  patch('nori.cli.send', side_effect=AssertionError('service contacted'))):
                self.assertEqual(main(), 0)
            self.assertEqual(snapshot(), before)
            self.assertNotIn('private fixture text', stdout.getvalue())
            review = json.loads(stdout.getvalue())
            self.assertEqual(review['reports_reviewed'], [1, 2, 3])
            findings = {item['finding']: item for item in review['findings']}
            self.assertEqual(findings['failed_check']['frequency'], 2)
            self.assertEqual(findings['repeated_failure']['task_ids'], [1, 2])
            self.assertEqual(findings['unreadable_report']['task_ids'], [4, 5])
            for rule in ('repeated_handoff', 'high_model_usage', 'over_reservation', 'missing_report_seal'):
                self.assertEqual(findings[rule]['task_ids'], [3])
            for item in findings.values():
                for evidence in item['evidence']:
                    for reference in evidence['references']:
                        path, _, pointer = reference.partition('#')
                        if not pointer:
                            self.assertTrue((reports / path).is_dir())
                            continue
                        value = json.loads((reports / path).read_text())
                        self.assertEqual(value['task'], evidence['task'])
                        for part in pointer.strip('/').split('/'):
                            value = value[int(part)] if isinstance(value, list) else value[part]
