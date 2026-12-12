import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys
import textwrap
from threading import Event, Thread
import unittest
from unittest.mock import patch

from nori import providers


def sse(*events):
    return b''.join(b'data: ' + json.dumps(event).encode() + b'\n\n' for event in events)


class ProviderLimitsTest(unittest.TestCase):
    def codex_wire(self):
        return {'model': 'model', 'stream': True, 'input': [
            {'type': 'message', 'role': 'developer',
             'content': [{'type': 'input_text', 'text': providers._SYSTEM}]},
            {'type': 'message', 'role': 'user',
             'content': [{'type': 'input_text', 'text': 'optional IDE context'}]},
            {'type': 'message', 'role': 'user',
             'content': [{'type': 'input_text', 'text': 'question'}]},
        ]}

    def test_claude_web_gateway_replaces_native_tools_with_hosted_web_only(self):
        native = {'stream': True, 'thinking': {'type': 'adaptive'}, 'output_config': {'effort': 'max'},
                  'system': [{'type': 'text', 'text': providers._SYSTEM},
                             {'type': 'text', 'text': 'Local workspace context'}],
                  'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'question'}]}],
                  'tools': [{'name': 'Bash'}, {'name': 'Read'}, {'name': 'mcp__test__tool'}]}
        data = sse(
            {'type': 'message_start', 'message': {'usage': {
                'input_tokens': 8, 'output_tokens': 1, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0}}},
            {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'Searching.'}},
            {'type': 'content_block_start', 'content_block': {'type': 'server_tool_use', 'name': 'web_search'}},
            {'type': 'content_block_start', 'content_block': {'type': 'web_search_tool_result',
                                                             'content': [{'type': 'web_search_result'}]}},
            {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'answer'}},
            {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 932}},
            {'type': 'message_stop'},
        )
        with (patch.object(providers, '_claude_usage', return_value=({'5-hour': 10}, {'extra_usage': {'is_enabled': False}})),
              patch.object(providers, '_request', return_value=data) as request):
            for tier, model, thinking in (
                ('quick', providers.WEB_MODELS['quick'], 'adaptive'),
                ('research', providers.WEB_MODELS['research'], 'between_tools'),
                ('research', 'custom-model', None),
            ):
                native['model'] = model
                self.assertEqual(providers._claude_call({}, native, model, 'question', 24, web_tier=tier),
                                 ('answer', 940, model))
                payload = request.call_args.args[3]
                tools = [{'type': 'web_search_20250305', 'name': 'web_search', 'max_uses': 1}]
                if tier == 'research':
                    tools.append({'type': 'web_fetch_20250910', 'name': 'web_fetch',
                                  'max_uses': 2, 'max_content_tokens': 450})
                self.assertEqual(payload['tools'], tools)
                self.assertEqual(payload['tool_choice'], {'type': 'auto'})
                self.assertEqual(payload['max_tokens'], 24)
                self.assertNotIn('Local workspace context', str(payload))
                self.assertEqual(payload.get('thinking'), {'type': thinking} if thinking else None)
                self.assertEqual(payload.get('output_config'), {'effort': 'low'} if thinking else None)

    def test_native_web_route_uses_no_cli_tools_and_denies_other_providers(self):
        command, _ = providers._native_command('claude', 'model', 'http://localhost', 24, False, '/tmp')
        self.assertEqual(command[command.index('--tools') + 1], '')
        self.assertEqual(command[command.index('--mcp-config') + 1], '{"mcpServers":{}}')
        self.assertEqual(command[command.index('--setting-sources') + 1], '')
        self.assertIn('--strict-mcp-config', command)
        self.assertIn('--no-session-persistence', command)
        with patch.object(providers, '_native') as native:
            for provider in ('codex', 'opencode'):
                with self.assertRaisesRegex(providers.ProviderError, 'no isolated web lookup'):
                    asyncio.run(providers.lookup(provider, 'model', 'quick', 'question'))
            native.assert_not_called()

    def test_codex_builds_a_tool_free_bounded_request(self):
        message = {'type': 'message', 'content': [{'type': 'output_text', 'text': 'Hello'}]}
        data = sse({'type': 'response.completed', 'response': {
            'output': [message], 'usage': {'total_tokens': 19, 'output_tokens': 3},
        }})
        ready = {'rate_limit': {'allowed': True}, 'credits': {'has_credits': False}}
        relayed = []
        with patch.object(providers, '_codex_usage', return_value=({'5-hour': 10}, ready)):
            with patch.object(providers, '_request', return_value=data) as request:
                reply = providers._codex_call({}, self.codex_wire(), 'model', 'question', 24,
                                              relay=relayed.append)
        self.assertEqual(reply, ('Hello', 19, 'model'))
        self.assertEqual(relayed, [data])
        self.assertEqual(request.call_count, 1)
        payload = request.call_args.args[3]
        self.assertEqual(payload['max_output_tokens'], 24)
        self.assertEqual(payload['input'][1]['content'][0]['text'], 'question')
        self.assertNotIn('optional IDE context', str(payload))
        self.assertFalse(payload['store'])
        self.assertEqual(payload['tools'], [])
        self.assertNotIn('previous_response_id', payload)

    def test_codex_blocks_use_of_extra_credits(self):
        ready = {'rate_limit': {'allowed': True}, 'credits': {'has_credits': True}}
        with patch.object(providers, '_codex_usage', return_value=({'5-hour': 10}, ready)):
            with patch.object(providers, '_request') as request:
                with self.assertRaises(providers.ProviderError):
                    providers._codex_call({}, self.codex_wire(), 'model', 'question', 24)
        request.assert_not_called()

    def test_claude_drops_cli_context_and_reports_capped_actual_usage(self):
        native = {'model': 'claude-haiku-example', 'stream': True,
                  'messages': [{'role': 'user', 'content': [
                      {'type': 'text', 'text': 'private CLI environment content'},
                      {'type': 'text', 'text': 'question'},
                  ]}],
                  'system': [{'type': 'text', 'text': 'private CLI setting'},
                             {'type': 'text', 'text': 'x-anthropic-billing-header: native'},
                             {'type': 'text', 'text': providers._SYSTEM}],
                  'tools': [{'name': 'Bash'}]}
        data = sse({'type': 'message_start', 'message': {'usage': {
            'input_tokens': 10, 'output_tokens': 0,
            'cache_creation_input_tokens': 4, 'cache_read_input_tokens': 5,
        }}}, {'type': 'message_delta', 'delta': {'stop_reason': 'max_tokens'},
              'usage': {'output_tokens': 16}}, {'type': 'message_stop'})
        ready = {'extra_usage': {'is_enabled': False}}
        with patch.object(providers, '_claude_usage', return_value=({'5-hour': 10}, ready)):
            with patch.object(providers, '_request', return_value=data) as request:
                with self.assertRaises(providers.ProviderError) as error:
                    providers._claude_call({}, native, 'claude-haiku-example', 'question', 16)
        self.assertEqual(error.exception.tokens, 35)
        self.assertEqual(request.call_count, 1)
        payload = request.call_args.args[3]
        self.assertEqual(payload['max_tokens'], 16)
        self.assertEqual(payload['messages'], [
            {'role': 'user', 'content': [{'type': 'text', 'text': 'question'}]},
        ])
        self.assertEqual(payload['tools'], [])
        self.assertNotIn('private CLI', str(payload))

    def test_opencode_rejects_metered_catalog_entry_before_inference(self):
        model = {
            'id': 'hy4-flash-free', 'type': 'chat',
            'go': {'monthly_usage': None, 'training': False},
            'api': {'chat-completions': {
                'base_url': f'https://{providers._GO_HOST}{providers._GO_CHAT_PATH}'}},
            'capabilities': {'reasoning': {'effort': ['none']}},
            'cost': {'text': {'input': {'price': 0}, 'output': {'price': 0}}},
        }
        self.assertTrue(providers._go_free_chat(model, 'none'))
        model['cost']['text']['output']['price'] = 1
        catalog = json.dumps({'data': [model]}).encode()
        with patch.object(providers, '_request', return_value=catalog) as request:
            with self.assertRaisesRegex(providers.ProviderError, 'no verified free'):
                providers._go_call({}, 'question', 24, False)
        request.assert_called_once_with(providers._GO_HOST, '/inference/go/v1/models', {}, timeout=12)

    def test_cancel_during_preflight_skips_the_inference_post(self):
        stopped = Event()
        stopped.set()
        with patch.object(providers.http.client, 'HTTPSConnection') as connection:
            with self.assertRaisesRegex(providers.ProviderError, 'before inference'):
                providers._request('example.invalid', '/messages', {}, {'max_tokens': 16},
                                   cancelled=stopped)
        connection.return_value.request.assert_not_called()

    def test_native_callback_accepts_only_one_upstream_request(self):
        # The fake CLI sends repeated requests while the first callback is open.
        # Waiting for the repeated POST's 409 before completing the first makes
        # the test independent of which side gets scheduled first.
        repeated = False

        def command(_provider, _model, endpoint, _limit, _strong, _workdir):
            script = '''
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from http.client import HTTPConnection
import sys
from urllib.parse import urlsplit
from urllib.request import urlopen
assert sys.stdin.buffer.read() == b'question'
url = urlsplit(sys.argv[1])
def post():
    c = HTTPConnection(url.hostname, url.port, timeout=4)
    c.request('POST', url.path + '/responses', '{}', {'Authorization': 'Bearer fake'})
    return c.getresponse().status
with ThreadPoolExecutor(2) as workers:
    a, b = workers.submit(post), workers.submit(post)
    finished, _ = wait((a, b), return_when=FIRST_COMPLETED)
    if next(iter(finished)).result() == 409:
        try: urlopen(sys.argv[2], timeout=3)
        except OSError: pass
'''
            return [sys.executable, '-c', script, endpoint, marker_url], {}

        marker = Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                marker.set()
                self.send_response(204)
                self.end_headers()

        marker_server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=marker_server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        marker_url = f'http://127.0.0.1:{marker_server.server_port}'
        calls = []

        def upstream(headers, body, _cancelled, _relay):
            calls.append((headers, body))
            return marker.wait(4)

        try:
            with patch.object(providers, '_native_command', side_effect=command):
                repeated = asyncio.run(providers._native('codex', 'model', 'question', 16, False, upstream))
        finally:
            marker_server.shutdown()
            marker_server.server_close()
        self.assertTrue(repeated)
        self.assertEqual(len(calls), 1)

    def test_cancelling_native_worker_stops_its_child(self):
        async def run():
            loop = asyncio.get_running_loop()
            connected = loop.create_future()
            released = asyncio.Event()

            async def accept(reader, writer):
                connected.set_result(writer)
                try:
                    await reader.read()
                finally:
                    writer.close()
                    await writer.wait_closed()
                    released.set()

            async with await asyncio.start_server(accept, '127.0.0.1', 0) as server:
                port = server.sockets[0].getsockname()[1]
                child = textwrap.dedent('''
                    import socket, sys
                    with socket.create_connection(('127.0.0.1', int(sys.argv[1]))) as s:
                        s.recv(1)
                ''')
                parent = textwrap.dedent('''
                    import subprocess, sys
                    subprocess.run([sys.executable, '-c', sys.argv[1], sys.argv[2]])
                ''')
                command = ([sys.executable, '-c', parent, child, str(port)], {})
                with patch.object(providers, '_native_command', return_value=command):
                    task = asyncio.create_task(providers._native('codex', 'model', 'question', 16, False, None))
                    try:
                        writer = await asyncio.wait_for(connected, 3)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    try:
                        await asyncio.wait_for(released.wait(), 3)
                    finally:
                        writer.close()

        asyncio.run(run())


def go_models(price=0):
    return {
        'id': 'hy4-flash-free', 'type': 'chat',
        'go': {'monthly_usage': None, 'training': False},
        'api': {'chat-completions': {
            'base_url': f'https://{providers._GO_HOST}{providers._GO_CHAT_PATH}'}},
        'capabilities': {'reasoning': {'effort': ['none']}},
        'cost': {'text': {'input': {'price': 0}, 'output': {'price': price}}},
    }, {'id': 'beam-free', 'type': 'chat',
        'go': {'monthly_usage': None, 'training': False},
        'api': {'chat-completions': {
            'base_url': f'https://{providers._GO_HOST}{providers._GO_CHAT_PATH}'}},
        'capabilities': {'reasoning': {'effort': ['medium']}},
        'cost': {'text': {'input': {'price': 0}, 'output': {'price': 0}}}}


class PreparedGoRouteTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        providers.discard_prepared()
        self.catalog_reads = 0
        self.price = 0

    def tearDown(self):
        providers.discard_prepared()

    def catalog(self, headers):
        self.catalog_reads += 1
        fast, strong = go_models(self.price)
        return {'data': [fast, strong]}

    async def headers(self):
        return {'Authorization': 'Bearer test'}

    def reply(self, *_args, **_kwargs):
        return json.dumps({'model': 'hy4-flash-free', 'choices': [{'message': {'content': 'hi'}}],
                           'usage': {'total_tokens': 5, 'completion_tokens': 1, 'cost': 0,
                                     'opencode': {'list_cost': 0, 'billing_source': 'free'}}}).encode()

    def patches(self):
        return (patch.object(providers, '_go_headers', self.headers),
                patch.object(providers, '_go_catalog', self.catalog),
                patch.object(providers, '_request', self.reply))

    async def test_prepared_route_skips_the_catalog_fetch_once(self):
        headers, catalog, request = self.patches()
        with headers, catalog, request:
            providers.prepare('opencode')
            await asyncio.sleep(0)
            self.assertEqual(await providers.infer('opencode', 'q', False, 64), ('hi', 5, 'hy4-flash-free'))
            self.assertEqual(self.catalog_reads, 1)
            # The prepared result is single use: the next call checks the catalog again.
            await providers.infer('opencode', 'q', False, 64)
            self.assertEqual(self.catalog_reads, 2)

    async def test_prepare_starts_one_check_and_ignores_other_providers(self):
        headers, catalog, request = self.patches()
        with headers, catalog, request:
            providers.prepare('claude')
            providers.prepare('codex')
            providers.prepare('opencode')
            providers.prepare('opencode')
            await asyncio.sleep(0.05)
            self.assertEqual(self.catalog_reads, 1)

    async def test_prepared_route_expires(self):
        headers, catalog, request = self.patches()
        with headers, catalog, request, patch.object(providers, '_GO_READY_SECONDS', -1):
            providers.prepare('opencode')
            await asyncio.sleep(0.05)
            await providers.infer('opencode', 'q', False, 64)
            self.assertEqual(self.catalog_reads, 2)

    async def test_prepared_route_never_allows_a_metered_catalog_entry(self):
        self.price = 1
        headers, catalog, request = self.patches()
        with headers, catalog, request:
            providers.prepare('opencode')
            await asyncio.sleep(0.05)
            with self.assertRaisesRegex(providers.ProviderError, 'no verified free companion'):
                await providers.infer('opencode', 'q', False, 64)
            self.assertEqual(self.catalog_reads, 2)  # The prepared check passed nothing, so it ran inline.

    async def test_failed_preparation_falls_back_to_the_inline_checks(self):
        calls = []

        async def headers():
            calls.append('headers')
            if len(calls) == 1:
                raise providers.ProviderError('Could not read the active OpenCode Go sign-in.')
            return {'Authorization': 'Bearer test'}

        _, catalog, request = self.patches()
        with patch.object(providers, '_go_headers', headers), catalog, request:
            providers.prepare('opencode')
            await asyncio.sleep(0.05)
            self.assertEqual((await providers.infer('opencode', 'q', False, 64))[0], 'hi')
            self.assertEqual(calls, ['headers', 'headers'])
            self.assertEqual(self.catalog_reads, 1)

    async def test_billing_checks_run_even_when_the_route_was_prepared(self):
        headers, catalog, _ = self.patches()
        bad = json.dumps({'model': 'hy4-flash-free', 'choices': [{'message': {'content': 'hi'}}],
                          'usage': {'total_tokens': 5, 'completion_tokens': 1, 'cost': 0.01,
                                    'opencode': {'list_cost': 0, 'billing_source': 'free'}}}).encode()
        with headers, catalog, patch.object(providers, '_request', return_value=bad):
            providers.prepare('opencode')
            await asyncio.sleep(0.05)
            with self.assertRaisesRegex(providers.ProviderError, 'zero billing'):
                await providers.infer('opencode', 'q', False, 64)
            self.assertEqual(self.catalog_reads, 1)
