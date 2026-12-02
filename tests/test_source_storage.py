"""Source-storage ACK regressions against a synthetic loopback HTTP server."""
import contextlib
import io
import os
import sqlite3
import tempfile
from unittest.mock import patch
import importlib.util
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import unittest
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / (name + '.py'))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


logger = load('aikub_telemetry_logger')
sessions = load('aikub_telemetry_sessions_snapshot')


def stored(batch=None):
    body = {'stored': True,
            'delivery': {'durable': True, 'destination': 'telemetry', 'status': 'STORED'},
            'erpImport': {'ok': False, 'queued': False, 'skipped': True,
                          'reason': 'ERP_DELIVERY_RETIRED'}}
    if batch is not None:
        body['batch'] = {'status': batch}
    return body


class SourceStorageTests(unittest.TestCase):
    replies: list[tuple[int, Any]] = []
    requests: list[bytes] = []

    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                cls.requests.append(self.rfile.read(int(self.headers['Content-Length'])))
                status, body = cls.replies.pop(0)
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format, *args):
                pass

        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.endpoint = f'http://127.0.0.1:{cls.server.server_port}/v1/telemetry/events'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        type(self).replies = []
        type(self).requests = []

    def log_ack(self, body, status=202):
        self.replies.append((status, body))
        return logger.post_event(self.endpoint, 'synthetic', 'bot', {'eventType': 'bot_logs'})

    def session_ack(self, body, index: Any = 1, count: Any = 1, status=202, payload=None):
        self.replies.append((status, body))
        if payload is None:
            payload = {'eventType': 'bot_sessions_snapshot', 'payload': {
                'sessions': {'chunkIndex': index, 'chunkCount': count}}}
        return sessions.send_payload_once(payload, self.endpoint, 'synthetic', 'bot', 2)

    def test_idle_check_needs_no_snapshot_manifest(self):
        payload = {'eventType': 'bot_sessions_check', 'payload': {'sessionsCheck': {'status': 'idle'}}}
        result = self.session_ack(stored(), payload=payload)
        self.assertTrue(result['ok'])
        self.assertNotIn('batch', result['response'])
        self.assertFalse(self.session_ack(stored(), payload={'eventType': 'bot_sessions_snapshot'})['ok'])

    def test_snapshot_source_ack_requires_final_coverage(self):
        for status in (200, 202):
            with self.subTest(status=status):
                self.assertTrue(self.session_ack(stored('PARTIAL'), 1, 2, status)['ok'])
                self.assertTrue(self.session_ack(stored('COMPLETE'), 2, 2, status)['ok'])
                self.assertTrue(self.session_ack(stored('COMPLETE'), status=status)['ok'])
        for batch in (None, {}, [], {'status': 'PARTIAL'}, {'status': 'complete'}):
            body = stored()
            body['batch'] = batch
            with self.subTest(batch=batch):
                self.assertFalse(self.session_ack(body)['ok'])
        for key in ('destination', 'durable'):
            body = stored('COMPLETE')
            del body['delivery'][key]
            self.assertFalse(self.session_ack(body)['ok'])
        body = stored('COMPLETE')
        body['delivery']['destination'] = 'erp'
        body['erpImport'] = {'ok': True}
        self.assertFalse(self.session_ack(body)['ok'])

    def test_session_cursor_replays_until_complete_then_idle_keeps_cursor(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with sqlite3.connect(home / 'state.db') as con:
                con.executescript("CREATE TABLE sessions (id TEXT, source TEXT, started_at REAL);"
                                  "INSERT INTO sessions VALUES ('s','cli',100);"
                                  "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, timestamp REAL, content TEXT);"
                                  "INSERT INTO messages VALUES (1,'s','user',101,'synthetic one');"
                                  "INSERT INTO messages VALUES (2,'s','assistant',102,'synthetic two');")
            sessions.write_state(home, {'lastMessageTimestamp': 100, 'messageIdsAtLastTimestamp': []})
            previous = sessions.state_path(home).read_bytes()
            env = {'HERMES_HOME': directory, 'AIKUB_TELEMETRY_URL': self.endpoint,
                   'AIKUB_TELEMETRY_BOTOPS_TOKEN': 'synthetic'}
            with patch.dict(os.environ, env, clear=True), \
                    patch('sys.argv', ['sessions', '--chunk-size', '1', '--retries', '1']), \
                    patch.object(sessions.time, 'sleep'), contextlib.redirect_stdout(io.StringIO()):
                self.replies.extend([(202, stored('PARTIAL'))] * 3)
                self.assertEqual(sessions.main(), 1)
                self.assertEqual(sessions.state_path(home).read_bytes(), previous)
                self.assertEqual(self.requests[1], self.requests[2])
                self.replies.extend([(202, stored('PARTIAL')), (202, stored('COMPLETE'))])
                self.assertEqual(sessions.main(), 0)
                saved = sessions.state_path(home).read_bytes()
                self.assertNotEqual(saved, previous)
                self.replies.append((202, stored()))
                self.assertEqual(sessions.main(), 0)
                self.assertEqual(sessions.state_path(home).read_bytes(), saved)
                self.assertEqual(json.loads(self.requests[-1])['eventType'], 'bot_sessions_check')
                # Collection errors remain failures even after durable error-event storage.
                with patch.object(sessions, 'collect_sessions_and_messages', side_effect=OSError('synthetic failure')):
                    self.replies.append((202, stored()))
                    self.assertEqual(sessions.main(), 1)
                self.assertEqual(sessions.state_path(home).read_bytes(), saved)
                self.assertFalse(self.replies)

    def test_log_cursor_needs_every_source_chunk(self):
        logs = load('aikub_telemetry_logs_incremental')
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / 'cursor.json'
            state_path.write_text('{"offset": 0}')
            previous = state_path.read_bytes()
            with patch.object(logs, 'STATE_PATH', state_path), \
                    patch.object(logs, 'load_base_logger', return_value=logger), \
                    patch.object(logger, 'build_payload', return_value={'payload': {}}), \
                    patch.object(logger, 'require_base_url', return_value=self.endpoint), \
                    patch.object(logger, 'require_token', return_value='synthetic'), \
                    patch.object(logs, 'collect_lines', return_value=([{'line': 1}, {'line': 2}], {'offset': 20})), \
                    patch.object(logs.time, 'sleep'), \
                    patch('sys.argv', ['logs', '--chunk-size', '1']), contextlib.redirect_stdout(io.StringIO()):
                invalid = stored()
                invalid['delivery']['destination'] = 'erp'
                self.replies.extend([(202, stored()), (202, invalid)])
                self.assertEqual(logs.main(), 1)
                self.assertEqual(state_path.read_bytes(), previous)
                self.replies.extend([(202, stored()), (202, stored())])
                self.assertEqual(logs.main(), 0)
                self.assertEqual(json.loads(state_path.read_text()), {'offset': 20})
                self.assertFalse(self.replies)

    def test_source_invalid_types_http_errors_and_retries(self):
        for key, values in {'stored': [None, False, 1, 'true'],
                            'durable': [None, False, 1, 'true'],
                            'destination': [None, 'erp', 'Telemetry']}.items():
            for value in values:
                body = stored('COMPLETE')
                (body if key == 'stored' else body['delivery'])[key] = value
                with self.subTest(key=key, value=value):
                    self.assertFalse(self.session_ack(body)['ok'])
        for index, count in ((True, 2), (0, 2), ('1', 2), (2, 2), (3, 2), (None, None)):
            self.assertFalse(self.session_ack(stored('PARTIAL'), index, count)['ok'])
        for raw in (b'', b'not-json', b'[]', b'null'):
            self.assertFalse(self.session_ack(raw)['ok'])
            self.assertFalse(self.log_ack(raw)['ok'])
        payload = {'payload': {'sessions': {'chunkIndex': 1, 'chunkCount': 1}}}
        for status in (400, 401, 403):
            self.replies.append((status, stored('COMPLETE')))
            result = sessions.send_payload(payload, self.endpoint, 'synthetic', 'bot', 2, retries=2)
            self.assertEqual(result['status'], status)
            self.assertEqual(result['attempts'], 1)
        for status in (429, 500, 503):
            self.replies.extend([(status, {}), (202, stored('COMPLETE'))])
            with patch.object(sessions.time, 'sleep'):
                result = sessions.send_payload(payload, self.endpoint, 'synthetic', 'bot', 2, retries=1)
            self.assertTrue(result['ok'])
            self.assertEqual(result['attempts'], 2)
            self.assertEqual(self.requests[-1], self.requests[-2])
        for status in (201, 204):
            self.assertFalse(self.session_ack(stored('COMPLETE'), status=status)['ok'])

    def test_logger_accepts_only_explicit_source_custody(self):
        for status in (200, 202):
            with self.subTest(status=status):
                body = stored()
                result = self.log_ack(body, status)
                self.assertTrue(result['ok'])
                self.assertEqual(result['body'], body)
        for key, values in {'stored': [None, False, 1, 'true'],
                            'durable': [None, False, 1, 'true'],
                            'destination': [None, 'erp', 'Telemetry'],
                            'status': [None, 'stored', 'FAILED']}.items():
            for value in values:
                body = stored()
                target = body if key == 'stored' else body['delivery']
                target[key] = value
                with self.subTest(key=key, value=value):
                    self.assertFalse(self.log_ack(body)['ok'])
            body = stored()
            del (body if key == 'stored' else body['delivery'])[key]
            self.assertFalse(self.log_ack(body)['ok'])
        for status in (201, 204, 400, 401, 429, 500, 503):
            self.assertFalse(self.log_ack(stored(), status)['ok'])
