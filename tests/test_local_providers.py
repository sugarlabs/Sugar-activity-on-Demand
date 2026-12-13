# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Local-model and Sugar-AI providers, exercised over real HTTP.

A small server stands in for each service and enforces the parts of its
contract that differ from the hosted OpenAI-style APIs.
"""

import http.server
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock

from llm.credentials import AODCredentialStore
from llm.providers import ProviderError
from llm.providers import _server_endpoint
from llm.providers import create_provider
from llm.providers import get_default_provider_name
from llm.providers import get_local_provider_name
from llm.providers import get_provider_statuses
from llm.providers import normalize_provider_name
from service.jobs import AODJobStore
from service.service import AODService
from service.sessions import AODSessionStore

_SOURCE = 'class GeneratedActivity:\n    pass\n'
_THINKING = '<think>Maybe {"title": "wrong"}? No.</think>\n'


class _Handler(http.server.BaseHTTPRequestHandler):

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers['Content-Length'])
        payload = json.loads(self.rfile.read(length).decode('utf-8'))
        server = self.server
        server.requests.append((self.path, dict(self.headers), payload))
        if server.failure is not None:
            return self._reply(*server.failure)
        if self.path == '/api/generate':
            if payload['stream']:
                return self._stream_ollama(server.answer)
            return self._reply(200, {
                'response': server.answer, 'done_reason': 'stop'})
        if self.path == '/v1/chat/completions':
            # LM Studio only accepts json_schema or text here.
            if 'response_format' in payload:
                return self._reply(400, {'error': 'bad response_format.type'})
            if payload.get('stream'):
                return self._stream(server.answer)
            return self._reply(200, _chat(server.answer))
        if self.path == '/ask-llm-prompted':
            if self.headers.get('X-API-Key') != 'sugar-key':
                return self._reply(401, {'detail': 'Invalid API key'})
            if payload['max_length'] > 8192:
                return self._reply(422, {'detail': [{'msg': 'too long'}]})
            return self._reply(200, _chat(server.answer))
        return self._reply(404, {'detail': 'Not Found'})

    def _reply(self, status, body):
        data = json.dumps(body).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _stream_ollama(self, answer):
        events = [{'response': answer[start:start + 20], 'done': False}
                  for start in range(0, len(answer), 20)]
        events.append(self.server.last_event)
        self.send_response(200)
        self.end_headers()
        for event in events:
            self.wfile.write(json.dumps(event).encode() + b'\n')

    def _stream(self, answer):
        self.send_response(200)
        self.end_headers()
        for start in range(0, len(answer), 20):
            event = {'choices': [{
                'delta': {'content': answer[start:start + 20]}}]}
            self.wfile.write(b'data: %s\n\n' % json.dumps(event).encode())
        self.wfile.write(b'data: [DONE]\n\n')


def _chat(answer):
    return {'choices': [{
        'message': {'role': 'assistant', 'content': answer},
        'finish_reason': 'stop',
    }]}


class _ServerTestCase(unittest.TestCase):

    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(
            ('127.0.0.1', 0), _Handler)
        self.server.requests = []
        self.server.answer = '{"title": "Fractions"}'
        self.server.failure = None
        self.server.last_event = {
            'response': '', 'done': True, 'done_reason': 'stop'}
        self.address = '127.0.0.1:%d' % self.server.server_port
        thread = threading.Thread(target=self.server.serve_forever)
        thread.daemon = True
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in list(os.environ):
            if name.startswith('AOD_') or name.endswith('_API_KEY') or \
                    name == 'OLLAMA_HOST':
                del os.environ[name]


class TestServerAddress(unittest.TestCase):

    def test_accepts_the_forms_people_type(self):
        path = '/v1/chat/completions'
        expected = 'http://localhost:1234' + path
        for address in ('localhost:1234',
                        ' http://localhost:1234/ ',
                        'http://localhost:1234/v1',
                        'http://localhost:1234/v1/',
                        expected):
            with self.subTest(address=address):
                self.assertEqual(expected, _server_endpoint(address, path))

    def test_keeps_https_and_reverse_proxy_prefix(self):
        self.assertEqual(
            'https://example.test/llm/api/generate',
            _server_endpoint('https://example.test/llm', '/api/generate'))

    def test_rejects_addresses_that_cannot_work(self):
        for address in ('', 'http://', 'ftp://host', 'file:///etc/passwd',
                        'localhost:port', 'http://host:99999',
                        'bad host', 'host:0', 'host:', 'user:pw@host',
                        'host?query', 'host#fragment'):
            with self.subTest(address=address):
                with self.assertRaises(ProviderError):
                    _server_endpoint(address, '/api/generate')


class TestLocalServerProvider(_ServerTestCase):

    def _provider(self, **kwargs):
        kwargs.setdefault('model', 'my-model')
        return create_provider(
            'local-server', endpoint=self.address, **kwargs)

    def test_plan_needs_no_key_and_survives_a_thinking_model(self):
        self.server.answer = _THINKING + '{"title": "Fractions"}'
        plan = self._provider().generate_plan('system', 'user')

        self.assertEqual({'title': 'Fractions'}, plan)
        _path, headers, payload = self.server.requests[0]
        self.assertNotIn('Authorization', headers)
        self.assertEqual('my-model', payload['model'])

    def test_environment_key_stays_with_its_server(self):
        os.environ['LOCAL_SERVER_API_KEY'] = 'key'
        self._provider().generate_plan('s', 'u')
        self.assertNotIn('Authorization', self.server.requests[0][1])
        os.environ['AOD_LOCAL_SERVER_ENDPOINT'] = self.address + '/v1'
        self._provider().generate_plan('s', 'u')
        self.assertEqual(
            'Bearer key', self.server.requests[1][1]['Authorization'])

    def test_optional_key_is_sent(self):
        self._provider(api_key='secret').generate_plan('system', 'user')
        self.assertEqual(
            'Bearer secret', self.server.requests[0][1]['Authorization'])

    def test_streams_source(self):
        self.server.answer = _THINKING + '```python\n%s```' % _SOURCE
        partials = []
        source = self._provider().generate_activity_source(
            'system', 'user', stream_callback=partials.append)

        self.assertEqual(_SOURCE, source)
        self.assertGreater(len(partials), 1)

    def test_model_name_is_required(self):
        with self.assertRaisesRegex(ProviderError, 'name of the model'):
            self._provider(model='')

    def test_waits_longer_than_a_cloud_timeout(self):
        with mock.patch('urllib.request.urlopen',
                        side_effect=OSError('stop')) as opener, \
                mock.patch('time.sleep'):
            with self.assertRaises(ProviderError):
                self._provider().generate_plan('s', 'u', timeout=60)
            with self.assertRaises(ProviderError):
                create_provider('ollama').generate_plan('s', 'u', timeout=60)
        for call in opener.call_args_list:
            self.assertEqual(900, call[1]['timeout'])


class TestOllamaProvider(_ServerTestCase):

    def test_streams_source(self):
        self.server.answer = '```python\n%s```' % _SOURCE
        partials = []
        source = create_provider(
            'ollama', endpoint=self.address).generate_activity_source(
                'system', 'user', stream_callback=partials.append)
        self.assertEqual(_SOURCE, source)
        self.assertGreater(len(partials), 1)

    def test_stream_failures_are_reported(self):
        provider = create_provider('ollama', endpoint=self.address)
        for event, message in (
                ({'error': 'model runner crashed'}, 'runner crashed'),
                ({'done': True, 'done_reason': 'length'}, 'truncated'),
                ({'response': 'x', 'done': False}, 'before finishing')):
            self.server.last_event = event
            with self.subTest(event=event):
                with self.assertRaisesRegex(ProviderError, message):
                    provider.generate_text(
                        's', 'u', stream_callback=lambda text: None)

    def test_plain_address_from_the_settings_reaches_the_api(self):
        provider = create_provider(
            'ollama', model='llama3.1', endpoint='http://' + self.address)
        self.assertEqual(
            {'title': 'Fractions'}, provider.generate_plan('s', 'u'))
        self.assertEqual('/api/generate', self.server.requests[0][0])

    def test_ollama_host_without_scheme(self):
        # Ollama's own documentation writes OLLAMA_HOST as host:port.
        os.environ['OLLAMA_HOST'] = self.address
        create_provider('ollama').generate_plan('s', 'u')
        self.assertEqual(1, len(self.server.requests))


class TestSugarAIProvider(_ServerTestCase):

    def _provider(self, api_key='sugar-key'):
        return create_provider(
            'sugar-ai', api_key=api_key, endpoint=self.address)

    def test_plan_uses_chat_mode_and_key_header(self):
        self.assertEqual(
            {'title': 'Fractions'},
            self._provider().generate_plan('system text', 'user text'))
        path, headers, payload = self.server.requests[0]
        self.assertEqual('/ask-llm-prompted', path)
        self.assertNotIn('Authorization', headers)
        self.assertTrue(payload['chat'])
        self.assertEqual(
            [('system', 'system text'), ('user', 'user text')],
            [(m['role'], m['content']) for m in payload['messages']])

    def test_output_budget_is_capped_to_what_the_server_accepts(self):
        self.server.answer = '```python\n%s```' % _SOURCE
        self.assertEqual(_SOURCE, self._provider().generate_activity_source(
            's', 'u', max_output_tokens=14000))

    def test_cut_off_source_is_reported(self):
        self.server.answer = '```python\n' + _SOURCE
        with self.assertRaisesRegex(ProviderError, 'truncated'):
            self._provider().generate_activity_source('s', 'u')

    def test_failures_do_not_spend_quota_on_retries(self):
        for status in (429, 500):
            self.server.requests.clear()
            self.server.failure = (status, {'detail': 'Daily request quota'})
            with self.subTest(status=status):
                with self.assertRaisesRegex(ProviderError, str(status)):
                    self._provider().generate_plan('s', 'u')
                self.assertEqual(1, len(self.server.requests))

    def test_key_is_required(self):
        with self.assertRaisesRegex(ProviderError, 'not configured'):
            self._provider(api_key='')

    def test_hosted_service_is_the_default(self):
        provider = create_provider('sugar-ai', api_key='sugar-key')
        self.assertEqual(
            'https://ai.sugarlabs.org/ask-llm-prompted', provider._endpoint)


class TestRegistration(_ServerTestCase):

    def test_new_providers_are_listed(self):
        statuses = {
            status['name']: status for status in get_provider_statuses()}
        self.assertFalse(statuses['local-server']['configured'])
        self.assertFalse(statuses['sugar-ai']['configured'])
        self.assertEqual('sugar-ai', normalize_provider_name('SugarAI'))
        # 'local' already means the offline template.
        self.assertEqual('local-template', normalize_provider_name('local'))

    def test_ollama_endpoint_alone_selects_ollama(self):
        os.environ['AOD_OLLAMA_ENDPOINT'] = self.address
        self.assertEqual('ollama', get_default_provider_name())
        self.assertEqual('ollama', get_local_provider_name())

    def test_environment_defaults(self):
        os.environ['AOD_LOCAL_SERVER_MODEL'] = 'my-model'
        self.assertEqual('local-server', get_default_provider_name())
        self.assertEqual('local-server', get_local_provider_name())
        os.environ['SUGAR_AI_API_KEY'] = 'sugar-key'
        self.assertEqual('sugar-ai', get_default_provider_name())


class TestSavedSettings(_ServerTestCase):

    def setUp(self):
        _ServerTestCase.setUp(self)
        self.root = tempfile.mkdtemp(prefix='aod-local-provider-test-')
        self.addCleanup(shutil.rmtree, self.root)
        self.service = self._new_service()

    def _new_service(self):
        service = AODService(
            AODJobStore(os.path.join(self.root, 'jobs')),
            credential_store=AODCredentialStore(
                os.path.join(self.root, 'profile'), secret_backend=False),
            session_store=AODSessionStore(
                os.path.join(self.root, 'sessions')),
        )
        self.addCleanup(service.shutdown)
        return service

    def test_local_server_is_remembered_after_restart(self):
        self.service.configure_provider(
            'local-server', model='my-model', endpoint=self.address,
            persist=True)
        service = self._new_service()

        self.assertEqual('local-server', service.preferred_provider_name())
        self.assertEqual(
            'local-server', service.preferred_local_provider_name())
        provider = service.resolve_provider('default')
        self.assertEqual('my-model', provider.model)
        provider.generate_plan('s', 'u')
        self.assertEqual(1, len(self.server.requests))

    def test_changing_server_does_not_forward_a_saved_key(self):
        self.service.configure_provider(
            'local-server', api_key='key', model='my-model',
            endpoint=self.address, persist=True)
        with self.assertRaisesRegex(ProviderError, 'another local server'):
            self.service.configure_provider(
                'local-server', model='my-model',
                endpoint='other.test', persist=True)
        provider = self.service.configure_provider(
            'local-server', model='new-model',
            endpoint='http://' + self.address + '/v1', persist=True)
        provider.generate_plan('s', 'u')
        self.assertEqual(
            'Bearer key', self.server.requests[0][1]['Authorization'])

    def test_last_saved_local_provider_wins(self):
        self.service.configure_provider(
            'ollama', model='llama3.1', persist=True)
        self.service.configure_provider(
            'local-server', model='my-model', persist=True)
        self.assertEqual(
            'local-server', self.service.preferred_local_provider_name())
        self.service.configure_provider(
            'ollama', model='llama3.1', persist=True)
        self.assertEqual(
            'ollama', self.service.preferred_local_provider_name())

    def test_unusable_settings_do_not_replace_working_ones(self):
        self.service.configure_provider(
            'ollama', model='llama3.1', endpoint=self.address, persist=True)
        for name, settings in (
                ('ollama', {'model': 'x', 'endpoint': 'http://'}),
                ('local-server', {'endpoint': self.address})):
            with self.subTest(name=name):
                with self.assertRaises(ProviderError):
                    self.service.configure_provider(
                        name, persist=True, **settings)
        self.assertEqual('ollama', self.service.preferred_provider_name())
        status = self.service.provider_credential_status('ollama')
        self.assertEqual('llama3.1', status['model'])
        self.assertEqual(self.address, status['endpoint'])

    def test_clearing_a_field_returns_to_the_default(self):
        self.service.configure_provider(
            'ollama', model='custom', endpoint=self.address, persist=True)
        provider = self.service.configure_provider(
            'ollama', model='custom', persist=True)
        self.assertEqual(
            'http://127.0.0.1:11434/api/generate', provider._endpoint)


if __name__ == '__main__':
    unittest.main()
