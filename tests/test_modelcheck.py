"""S6.10: model availability watchdog. Fixture level: a fake catalog, a fake notifier, stubbed tools. No inference."""
import asyncio
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from nori import cli, modelcheck, providers
from nori.store import Store
from nori.supervisor import Supervisor

ROOT = Path(__file__).resolve().parent.parent
GO_BASE = f'https://{providers._GO_HOST}{providers._GO_CHAT_PATH}'


def entry(model, *, price=0, efforts=('none', 'medium'), name=None, kind='chat', training=False):
    return {'id': model, 'type': kind, 'name': name or model,
            'go': {'monthly_usage': None, 'training': training},
            'api': {'chat-completions': {'base_url': GO_BASE}},
            'capabilities': {'reasoning': {'effort': list(efforts)}},
            'cost': {'text': {'input': {'price': price, 'cache': {'read': 0}}, 'output': {'price': price}}}}


def catalog(*records):
    return {'object': 'list', 'data': list(records)}


# The live shape seen on 2026-11-26: hy4-flash-free is free only at effort none, beam-free only at
# medium, and two other names say Free or cost $0 but fail the rule that calls use.
LIVE = catalog(entry('hy4-flash-free', efforts=('none',), name='Hy4 flash Free'),
               entry('beam-free', efforts=('medium',), name='Beam Free'),
               entry('iceman-contributor-free', efforts=('low',), name='Iceman Contributor Free'),
               entry('hungerg-free', training=True, name='HungerG Free'),
               entry('paid-model', price=2, name='Paid Model'))


def patch_catalog(value, error=''):
    return patch.object(modelcheck, 'read_catalog', AsyncMock(return_value=(value, error)))


class ClassifyTest(unittest.TestCase):
    def slot(self, model, role='companion', provider='opencode', web=False):
        return modelcheck.Slot(provider, role, model, web)

    def test_listed_free_model_is_ok(self):
        row = modelcheck.classify(self.slot('hy4-flash-free'), LIVE)
        self.assertEqual(row['status'], modelcheck.OK)
        self.assertEqual(row['name'], 'Hy4 flash Free')

    def test_missing_model(self):
        row = modelcheck.classify(self.slot('gone-free'), LIVE)
        self.assertEqual(row['status'], modelcheck.MISSING)
        self.assertIn('not listed', row['detail'])

    def test_model_that_became_paid(self):
        gone_paid = catalog(entry('hy4-flash-free', price=0.5, efforts=('none',)))
        row = modelcheck.classify(self.slot('hy4-flash-free'), gone_paid)
        self.assertEqual(row['status'], modelcheck.NOT_FREE)
        self.assertIn('could be charged', row['detail'])

    def test_free_depends_on_the_role_effort(self):
        # beam-free is free for the specialist route (medium) but not for the companion route (none).
        self.assertEqual(modelcheck.classify(self.slot('beam-free', 'specialist'), LIVE)['status'], modelcheck.OK)
        self.assertEqual(modelcheck.classify(self.slot('beam-free', 'companion'), LIVE)['status'], modelcheck.NOT_FREE)

    def test_claude_and_codex_are_unverifiable_not_guessed(self):
        for provider in ('claude', 'codex'):
            row = modelcheck.classify(self.slot('whatever', provider=provider), LIVE)
            self.assertEqual(row['status'], modelcheck.UNVERIFIABLE)
            self.assertIn('no read-only model list', row['detail'])
            self.assertIn('Nothing was marked unavailable', row['detail'])

    def test_unreadable_catalog_is_unverifiable_never_missing(self):
        for value in (None, {'data': 'garbage'}):
            row = modelcheck.classify(self.slot('hy4-flash-free'), value, 'Could not read the OpenCode Go catalog (offline).')
            self.assertEqual(row['status'], modelcheck.UNVERIFIABLE)
            self.assertIn('nothing was marked unavailable', row['detail'])


class AlternativesTest(unittest.TestCase):
    def test_only_models_the_call_rule_accepts_are_offered(self):
        everything = catalog(entry('good-free', name='Good Free'), entry('iceman-contributor-free', efforts=('low',), name='Iceman Contributor Free'),
                             entry('hungerg-free', training=True, name='HungerG Free'), entry('paid-model', price=3),
                             entry('embed', kind='embedding'), entry('lookalike-free', price=0.001, name='Looks Free'),
                             entry('gone-free', name='Gone'))
        offered = modelcheck.free_alternatives(everything, 'specialist', exclude={'gone-free'})
        self.assertEqual([a['id'] for a in offered], ['good-free'])
        self.assertIn('free chat', offered[0]['label'])
        self.assertIn('Good Free', offered[0]['label'])
        for bad in ('iceman-contributor-free', 'hungerg-free', 'paid-model', 'embed', 'lookalike-free', 'gone-free'):
            self.assertNotIn(bad, [a['id'] for a in offered])

    def test_duplicate_listing_is_not_offered(self):
        self.assertEqual(modelcheck.free_alternatives(catalog(entry('twin-free'), entry('twin-free')), 'companion'), [])

    def test_empty_when_nothing_else_is_free(self):
        self.assertEqual(modelcheck.free_alternatives(LIVE, 'companion', exclude={'hy4-flash-free'}), [])
        self.assertEqual(modelcheck.free_alternatives(None, 'companion'), [])


class CheckTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name) / 'nori'

    async def test_default_setup_checks_the_pair_and_both_web_models(self):
        with patch_catalog(LIVE) as read:
            result = await modelcheck.check({})
        read.assert_awaited_once()
        self.assertEqual([(r['slot'], r['model'], r['status']) for r in result['models']], [
            ('opencode.companion', 'hy4-flash-free', 'ok'), ('opencode.specialist', 'beam-free', 'ok'),
            ('web.quick', 'claude-haiku-5-5', 'unverifiable'), ('web.research', 'claude-sonnet-5-5', 'unverifiable')])
        self.assertEqual(result['exit_code'], 2)
        self.assertEqual(result['problems'], [])

    async def test_missing_model_exits_nonzero_and_lists_alternatives(self):
        bare = catalog(entry('beam-free', efforts=('medium',)), entry('other-free', efforts=('none',), name='Other Free'))
        with patch_catalog(bare):
            result = await modelcheck.check({})
        self.assertEqual(result['exit_code'], 1)
        self.assertEqual(result['problems'], ['opencode.companion'])
        self.assertEqual([a['id'] for a in result['alternatives']['opencode.companion']], ['other-free'])

    async def test_model_that_became_paid_exits_nonzero(self):
        with patch_catalog(catalog(entry('hy4-flash-free', price=1, efforts=('none',)), entry('beam-free', efforts=('medium',)))):
            result = await modelcheck.check({})
        self.assertEqual(result['exit_code'], 1)
        self.assertEqual(result['models'][0]['status'], modelcheck.NOT_FREE)
        self.assertEqual(result['alternatives']['opencode.companion'], [])

    async def test_provider_without_a_model_list_is_unverifiable_and_makes_no_catalog_request(self):
        for provider in ('claude', 'codex'):
            with patch_catalog(LIVE) as read:
                result = await modelcheck.check({'provider': provider})
            read.assert_not_awaited()
            self.assertEqual({r['status'] for r in result['models']}, {modelcheck.UNVERIFIABLE})
            self.assertEqual((result['exit_code'], result['problems']), (2, []))

    async def test_catalog_outage_does_not_warn_that_a_model_is_gone(self):
        notify = MagicMock(return_value=True)
        with patch_catalog(None, 'Could not read the OpenCode Go catalog (offline).'):
            result = await modelcheck.run(self.dir, notify='always', notifier=notify)
        notify.assert_not_called()
        self.assertEqual(result['problems'], [])
        self.assertEqual(result['exit_code'], 2)
        self.assertNotIn(modelcheck.MISSING, [r['status'] for r in result['models']])

    async def test_configured_replacements_and_all_presets_are_checked(self):
        store = Store(self.dir)
        store.set('model_opencode_specialist', 'other-free')
        store.set('web_model_quick', 'claude-haiku-9')
        store.db.close()
        slots = modelcheck.configured_slots(modelcheck.read_settings(self.dir), all_presets=True)
        self.assertEqual([s.key for s in slots], ['opencode.companion', 'opencode.specialist', 'claude.companion',
                                                  'claude.specialist', 'codex.companion', 'codex.specialist',
                                                  'web.quick', 'web.research'])
        self.assertEqual({s.key: s.model for s in slots}['opencode.specialist'], 'other-free')
        self.assertEqual({s.key: s.model for s in slots}['web.quick'], 'claude-haiku-9')

    async def test_unreadable_settings_are_unverifiable_not_checked_as_defaults(self):
        self.dir.mkdir(parents=True)
        (self.dir / 'tasks.sqlite3').write_bytes(b'this is not a database' * 100)
        notify = MagicMock()
        with patch_catalog(LIVE) as read:
            result = await modelcheck.run(self.dir, notify='always', notifier=notify)
        read.assert_not_awaited()
        notify.assert_not_called()
        self.assertEqual({row['status'] for row in result['models']}, {modelcheck.UNVERIFIABLE})
        self.assertIn("settings could not be read", result['models'][0]['detail'])
        self.assertEqual((result['exit_code'], result['problems']), (2, []))

    async def test_reading_settings_never_creates_state(self):
        self.assertEqual(modelcheck.read_settings(self.dir), {})
        self.assertFalse(self.dir.exists())

    async def test_result_is_saved_privately_with_the_last_status(self):
        with patch_catalog(catalog(entry('beam-free', efforts=('medium',)))):
            await modelcheck.run(self.dir)
        path = self.dir / modelcheck.RESULT_FILE
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        saved = json.loads(path.read_text())
        self.assertEqual(saved['problems'], ['opencode.companion'])
        self.assertRegex(saved['checked_text'], r'^\d{4}-\d\d-\d\d \d\d:\d\d \S+$')
        self.assertEqual(modelcheck.load_result(self.dir)['signature'], saved['signature'])

    async def test_desktop_notification_is_sent_once_per_new_problem(self):
        notify = MagicMock(return_value=True)
        bare = catalog(entry('beam-free', efforts=('medium',)))
        with patch_catalog(bare):
            first = await modelcheck.run(self.dir, notify='changed', notifier=notify)
            second = await modelcheck.run(self.dir, notify='changed', notifier=notify)
            third = await modelcheck.run(self.dir, notify='always', notifier=notify)
        self.assertEqual((first['notified'], second['notified'], third['notified']), (True, False, True))
        self.assertEqual(notify.call_count, 2)
        title, body = notify.call_args.args
        self.assertIn('free model is gone', title)
        self.assertIn('hy4-flash-free', body)
        self.assertIn('Nothing was switched', body)

    async def test_nothing_is_notified_when_all_is_well(self):
        notify = MagicMock()
        with patch_catalog(LIVE):
            await modelcheck.run(self.dir, notify='always', notifier=notify)
        notify.assert_not_called()

    def test_notify_send_command(self):
        runner = MagicMock(return_value=SimpleNamespace(returncode=0))
        self.assertTrue(modelcheck.notify_desktop('Title', 'Body', runner))
        command = runner.call_args.args[0]
        self.assertEqual(command[0], 'notify-send')
        self.assertEqual(command[-2:], ['Title', 'Body'])
        self.assertIn('--urgency=critical', command)
        runner = MagicMock(side_effect=FileNotFoundError)
        self.assertFalse(modelcheck.notify_desktop('Title', 'Body', runner))

    async def test_check_makes_no_inference_request(self):
        post = MagicMock()
        with patch.object(providers, '_go_headers', AsyncMock(return_value={})), \
                patch.object(providers, '_request', return_value=json.dumps(LIVE).encode()) as request, \
                patch.object(providers, 'infer', post), patch.object(providers, 'lookup', post):
            result = await modelcheck.check({})
        post.assert_not_called()
        request.assert_called_once_with(providers._GO_HOST, '/inference/go/v1/models', {}, timeout=12)
        self.assertEqual(result['exit_code'], 2)


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name) / 'nori'
        self.sent = []

        async def send(cmd, value, issued):
            self.sent.append((cmd, value))
        patcher = patch.object(cli, 'send', send)
        patcher.start()
        self.addCleanup(patcher.stop)
        state = patch.object(cli, 'STATE', self.dir)
        state.start()
        self.addCleanup(state.stop)

    def run_cli(self, flags, found):
        out = io.StringIO()
        with patch_catalog(found), redirect_stdout(out):
            code = cli.check_models(flags)
        return code, out.getvalue()

    def test_exit_status_and_table(self):
        code, text = self.run_cli([], LIVE)
        self.assertEqual(code, 2)
        self.assertIn('unverifiable', text)
        self.assertIn('Some models cannot be checked read-only', text)
        code, text = self.run_cli([], catalog(entry('beam-free', efforts=('medium',))))
        self.assertEqual(code, 1)
        self.assertIn('missing', text)
        self.assertIn('Nothing was switched', text)
        self.assertIn('No verified free alternative is listed right now for opencode.companion', text)

    def test_json_output_and_running_service_is_told(self):
        code, text = self.run_cli(['--json', '--notify'], catalog(entry('beam-free', efforts=('medium',))))
        self.assertEqual(json.loads(text)['problems'], ['opencode.companion'])
        self.assertEqual(self.sent, [('models-refresh', 'announce')])
        with patch_catalog(catalog(entry('beam-free', efforts=('medium',)))), redirect_stdout(io.StringIO()):
            cli.check_models(['--notify'])
        self.assertEqual(self.sent[-1], ('models-refresh', ''))  # the same problem is not announced twice

    def test_a_service_that_is_not_running_does_not_fail_the_check(self):
        async def refused(*_):
            raise ConnectionRefusedError
        with patch.object(cli, 'send', refused):
            code, _ = self.run_cli([], LIVE)
        self.assertEqual(code, 2)

    def test_unknown_option_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'check-models'):
            cli.check_models(['--fix'])


class SupervisorWatchdogTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'state')
        self.store.set('workspace', self.temp.name)
        self.addCleanup(self.store.db.close)
        self.addCleanup(providers.configure_models, {})
        self.events = []
        self.verify = AsyncMock()
        self.core = Supervisor(self.store, self.events.append, AsyncMock(), AsyncMock(), AsyncMock(),
                               models=SimpleNamespace(verify=self.verify))
        self.addAsyncCleanup(self.core.close)

    async def pick(self, value):
        await self.core.dispatch('model-replace', value)
        await self.core.model_task

    async def record(self, found, **options):
        with patch_catalog(found):
            return await modelcheck.run(self.store.dir, **options)

    def overrides(self):
        return [key for key in ('model_opencode_companion', 'model_opencode_specialist', 'web_model_quick')
                if self.store.get(key, None)]

    async def test_missing_model_is_marked_refused_and_never_auto_swapped(self):
        gone = catalog(entry('beam-free', efforts=('medium',)), entry('other-free', efforts=('none',), name='Other Free'))
        with patch_catalog(gone):
            result = await self.core.run_model_check('changed')
        self.assertEqual(result['problems'], ['opencode.companion'])
        # Nothing changed: same model, no saved override, still the same provider.
        self.assertEqual(providers.model_pair('opencode'), ('hy4-flash-free', 'beam-free'))
        self.assertEqual(self.overrides(), [])
        self.assertEqual(self.core.provider, 'opencode')
        self.assertEqual(self.verify.await_count, 0)
        # Calls to it are refused with a plain message, as before.
        with patch.object(providers, '_request', return_value=json.dumps(gone).encode()):
            with self.assertRaisesRegex(providers.ProviderError, 'hy4-flash-free.*Nothing was switched'):
                providers._go_call({}, 'q', 24, False)
        # The card says which model is gone, that nothing was switched, and offers the verified free one.
        card = [e for e in self.events if e.get('phase') == 'models'][-1]
        self.assertIn('hy4-flash-free', card['text'])
        self.assertIn('Nothing was switched', card['text'])
        (problem,) = card['model_problems']
        self.assertEqual((problem['slot'], problem['status']), ('opencode.companion', 'missing'))
        self.assertEqual([a['id'] for a in problem['alternatives']], ['other-free'])
        self.assertIn('free chat', problem['alternatives'][0]['label'])

    async def test_start_check_shows_the_card_again_while_a_model_is_still_gone(self):
        gone = catalog(entry('beam-free', efforts=('medium',)))
        notify = MagicMock(return_value=True)
        with patch_catalog(gone), patch.object(modelcheck, 'notify_desktop', notify):
            await self.core.run_model_check('always')
            first = len([e for e in self.events if e.get('phase') == 'models'])
            await self.core.run_model_check('always')  # a later start, same problem: reminded again
        self.assertEqual(first, 1)
        self.assertEqual(len([e for e in self.events if e.get('phase') == 'models']), 2)
        self.assertEqual(notify.call_count, 2)
        self.assertEqual(self.overrides(), [])

    async def test_card_waits_while_the_desktop_is_locked_then_appears(self):
        self.core.locked = True
        with patch_catalog(catalog(entry('beam-free', efforts=('medium',)))):
            await self.core.run_model_check('changed')
        self.assertFalse([e for e in self.events if e.get('phase') == 'models'])
        self.assertTrue(self.core.model_card_due)
        self.core.locked = False
        self.core.deliver_saved()
        self.assertTrue([e for e in self.events if e.get('phase') == 'models'])

    async def test_timer_poke_shows_the_card_even_while_locked_and_ignores_the_resolved(self):
        await self.record(catalog(entry('beam-free', efforts=('medium',))))
        self.core.locked = True
        self.assertEqual(await self.core.dispatch('models-refresh', 'announce'), {'problems': 1})
        self.assertTrue(self.core.model_card_due)
        self.core.locked = False
        self.core.deliver_saved()
        self.assertEqual(self.events[-1]['phase'], 'models')

    async def test_model_only_problem_free_provider_other_than_selected_is_not_shown(self):
        await self.record(catalog(entry('hy4-flash-free', efforts=('none',))), all_presets=False)
        self.store.set('provider', 'claude')
        self.core.provider = 'claude'
        self.assertEqual(self.core.load_model_problems(), [])

    async def test_picker_choice_is_reverified_before_it_is_saved(self):
        await self.record(catalog(entry('beam-free', efforts=('medium',)), entry('other-free', efforts=('none',))))
        self.core.load_model_problems()
        # The model was listed when the card appeared but has vanished by the time it is chosen.
        self.verify.return_value = {'status': 'missing', 'detail': 'other-free is not listed in the live OpenCode Go catalog.'}
        await self.pick('opencode.companion other-free')
        self.assertEqual(self.events[-1]['phase'], 'paused')
        self.assertRegex(self.events[-1]['text'], 'other-free is not listed.*Nothing was changed')
        self.verify.assert_awaited_once_with('opencode', 'companion', 'other-free', False)
        self.assertEqual(self.overrides(), [])
        self.assertEqual(providers.model_pair('opencode')[0], 'hy4-flash-free')
        # Now it verifies: it is saved, used by calls and the problem clears.
        self.verify.return_value = {'status': 'ok', 'detail': 'listed as free chat'}
        await self.pick('opencode.companion other-free')
        self.assertEqual(self.verify.await_count, 2)
        self.assertEqual(self.store.get('model_opencode_companion', None), 'other-free')
        self.assertEqual(providers.model_pair('opencode'), ('other-free', 'beam-free'))
        self.assertEqual(providers._go_route(False), ('other-free', 'none'))
        self.assertEqual(self.core.model_problems, [])
        self.assertIn('other-free', self.events[-1]['text'])

    async def test_command_line_replacement_uses_the_same_verified_path(self):
        self.verify.return_value = {'status': 'not_free', 'detail': 'paid-model is still listed, but no longer as free chat.'}
        with self.assertRaisesRegex(ValueError, 'no longer as free chat.*Nothing was changed'):
            await self.core.dispatch('model-pair', 'opencode specialist paid-model')
        self.assertEqual(self.overrides(), [])
        self.verify.return_value = {'status': 'ok', 'detail': 'ok'}
        result = await self.core.dispatch('model-pair', 'opencode specialist better-free')
        self.assertEqual(result, {'provider': 'opencode', 'companion': 'hy4-flash-free', 'specialist': 'better-free'})
        self.verify.assert_awaited_with('opencode', 'specialist', 'better-free', False)
        # default restores the shipped name.
        result = await self.core.dispatch('model-pair', 'opencode specialist default')
        self.assertEqual(result['specialist'], 'beam-free')
        self.assertEqual(self.overrides(), [])

    async def test_web_models_accept_only_verified_names(self):
        self.verify.return_value = {'status': 'unverifiable', 'detail': 'Claude Code has no read-only model list.'}
        with self.assertRaisesRegex(ValueError, 'no read-only model list.*Nothing was changed'):
            await self.core.dispatch('web-models', 'quick claude-haiku-9')
        self.assertEqual(self.overrides(), [])
        self.assertEqual((await self.core.dispatch('web-models', 'quick default'))['quick'], providers.WEB_MODELS['quick'])

    async def test_without_a_verifier_no_model_can_be_chosen(self):
        core = Supervisor(self.store, self.events.append, AsyncMock(), AsyncMock(), AsyncMock())
        self.addAsyncCleanup(core.close)
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            await core.dispatch('model-pair', 'opencode companion some-free')

    async def test_real_verification_refuses_paid_and_unlisted_names(self):
        # The same gate the picker and the command line use, with the live-shaped catalog.
        with patch_catalog(LIVE):
            for model, status in (('iceman-contributor-free', 'not_free'), ('paid-model', 'not_free'),
                                  ('nope', 'missing'), ('hy4-flash-free', 'ok')):
                self.assertEqual((await modelcheck.verify('opencode', 'companion', model))['status'], status, model)
            self.assertEqual((await modelcheck.verify('claude', 'companion', 'claude-haiku-5-5'))['status'], 'unverifiable')
        core = Supervisor(self.store, self.events.append, AsyncMock(), AsyncMock(), AsyncMock(), models=modelcheck)
        self.addAsyncCleanup(core.close)
        with patch_catalog(LIVE):
            with self.assertRaisesRegex(ValueError, 'iceman-contributor-free'):
                await core.dispatch('model-pair', 'opencode companion iceman-contributor-free')
        self.assertEqual(self.overrides(), [])

    async def test_picker_slots_are_validated(self):
        for value in ('', 'opencode.companion', 'opencode.nobody x', 'web.quick default', 'a b c', 'opencode.companion bad;name'):
            with self.assertRaises(ValueError, msg=value):
                await self.core.dispatch('model-replace', value)

    async def test_picker_commands_return_at_once_so_the_overlay_loop_never_waits_on_the_network(self):
        release = asyncio.Event()

        async def slow(*_):
            await release.wait()
            return {'status': 'ok', 'detail': 'listed as free chat'}
        self.verify.side_effect = slow
        reply = await asyncio.wait_for(self.core.dispatch('model-replace', 'opencode.companion other-free'), 1)
        self.assertIsInstance(reply, dict)
        self.assertEqual(self.overrides(), [])  # still waiting on the live check
        with self.assertRaisesRegex(ValueError, 'already running'):
            await self.core.dispatch('model-replace', 'opencode.specialist other-free')
        # Other overlay commands are served meanwhile.
        self.assertEqual(await self.core.dispatch('seen', 'none'), {})
        release.set()
        await self.core.model_task
        self.assertEqual(self.store.get('model_opencode_companion', None), 'other-free')
        self.assertEqual(self.events[-1]['phase'], 'report')

    async def test_closing_cancels_a_model_check_in_flight(self):
        async def hang(*_):
            await asyncio.Event().wait()
        self.verify.side_effect = hang
        await self.core.dispatch('model-replace', 'opencode.companion other-free')
        await asyncio.sleep(0)
        await self.core.close()
        self.assertTrue(self.core.model_task.done())
        self.assertEqual(self.overrides(), [])

    async def test_manual_check_with_no_problems_says_so(self):
        with patch_catalog(LIVE):
            await self.core.dispatch('models-check')
            await self.core.model_task
        self.assertEqual(self.events[-1]['phase'], 'report')
        self.assertIn('None is gone', self.events[-1]['text'])


class PreparedRouteTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_prepared_check_is_not_reused_for_a_replacement_model(self):
        self.addCleanup(providers.configure_models, {})
        self.addCleanup(providers.discard_prepared)
        found = catalog(entry('hy4-flash-free', efforts=('none',)), entry('beam-free', efforts=('medium',)))
        reads = []

        def read(headers):
            reads.append(1)
            return found
        with patch.object(providers, '_go_headers', AsyncMock(return_value={})), \
                patch.object(providers, '_go_catalog', read), patch.object(providers, '_request', return_value=json.dumps({
                    'model': 'hy4-flash-free', 'choices': [{'message': {'content': 'hi'}, 'finish_reason': 'stop'}],
                    'usage': {'total_tokens': 3, 'completion_tokens': 1, 'cost': 0,
                              'opencode': {'list_cost': 0, 'billing_source': 'go'}}}).encode()):
            providers.prepare('opencode')
            await asyncio.sleep(0.05)
            await providers.infer('opencode', 'q', False, 64)
            self.assertEqual(len(reads), 1)  # prepared: no second catalog read
            providers.prepare('opencode')
            await asyncio.sleep(0.05)
            providers.configure_models({'opencode.companion': 'unlisted-free'})
            with self.assertRaisesRegex(providers.ProviderError, 'unlisted-free'):
                await providers.infer('opencode', 'q', False, 64)


class UnitFileTest(unittest.TestCase):
    def read(self, name):
        return (ROOT / 'desktop' / name).read_text()

    def test_timer_runs_every_six_hours_and_catches_up(self):
        timer = self.read('nori-model-check.timer.in')
        self.assertIn('OnCalendar=*-*-* 00/6:00:00', timer)
        self.assertIn('Persistent=true', timer)
        self.assertIn('Unit=nori-model-check.service', timer)
        self.assertIn('WantedBy=timers.target', timer)
        self.assertNotIn('OnUnitActiveSec', timer)
        self.assertTrue(timer.startswith('# Managed by PcCompanion/bin/install.\n'))

    def test_service_is_a_oneshot_that_runs_the_script_and_honours_the_stop_latch(self):
        service = self.read('nori-model-check.service.in')
        self.assertIn('Type=oneshot', service)
        self.assertIn('ExecStart=%h/.local/bin/nori check-models --notify', service)
        self.assertIn('SuccessExitStatus=2', service)
        self.assertIn('ConditionPathExists=!%h/.local/state/nori/STOPPED', service)
        self.assertIn('opencode/latest/node_modules/.bin', service)  # so opencode auth export resolves
        self.assertTrue(service.startswith('# Managed by PcCompanion/bin/install.\n'))
        self.assertNotIn('[Install]', service)

    def test_the_systemd_analyzer_reads_the_calendar_as_every_six_hours(self):
        if subprocess.run(['which', 'systemd-analyze'], capture_output=True).returncode:
            self.skipTest('systemd-analyze is not available')
        result = subprocess.run(['systemd-analyze', 'calendar', '*-*-* 00/6:00:00', '--iterations=4'],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Iteration #4', result.stdout)


if __name__ == '__main__':
    unittest.main()
