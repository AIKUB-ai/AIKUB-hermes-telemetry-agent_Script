"""Offline CLI/SQLite/HTTP-boundary tests for the session-check contract."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location(
    'sessions_check', Path(__file__).resolve().parents[1] / 'scripts/aikub_telemetry_sessions_snapshot.py')
sessions = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sessions)


class SessionsCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        with sqlite3.connect(self.home / 'state.db') as con:
            con.execute('CREATE TABLE sessions (id TEXT, source TEXT, started_at REAL)')
            con.execute('CREATE TABLE messages (id INTEGER, session_id TEXT, role TEXT, timestamp REAL, content TEXT)')
        self.cursor = sessions.state_path(self.home)
        self.cursor.parent.mkdir()
        self.original = b'{ "lastMessageTimestamp": 100, "messageIdsAtLastTimestamp": ["1"], "custom": true }\n'
        self.cursor.write_bytes(self.original)
        self.requests = []
        self.ack = {'erpImport': {'ok': True}}
        self.status = 201
        self.http = patch.object(sessions.urllib.request, 'urlopen', side_effect=self.respond)
        self.http.start()
        self.addCleanup(self.http.stop)

    def respond(self, request, timeout):
        self.requests.append(json.loads(request.data))
        response = Mock(status=self.status)
        response.read.return_value = json.dumps(self.ack).encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        return response

    def cli(self, *args, bot_id=None):
        env = {'HERMES_HOME': str(self.home), 'AIKUB_TELEMETRY_URL': 'https://offline.invalid',
               'AIKUB_TELEMETRY_BOTOPS_TOKEN': 'synthetic'}
        if bot_id:
            env['AIKUB_TELEMETRY_BOT_ID'] = bot_id
        output = io.StringIO()
        with patch.dict(sessions.os.environ, env, clear=True), \
                patch('sys.argv', ['sessions', '--retries', '0', *args]), contextlib.redirect_stdout(output):
            code = sessions.main()
        return code, json.loads(output.getvalue())

    def test_idle_durable_ack_and_explicit_identity(self):
        self.status = 202
        self.ack = {'stored': True, 'delivery': {'durable': True, 'status': 'PENDING'}}
        code, result = self.cli(bot_id='synthetic-bot')
        self.assertEqual(code, 0)
        self.assertEqual(self.requests[0]['botId'], 'synthetic-bot')
        self.assertEqual(self.cursor.read_bytes(), self.original)
        self.assertEqual(result['delivery'], 'accepted')

    def test_idle_network_failure_preserves_cursor(self):
        with patch.object(sessions.urllib.request, 'urlopen', side_effect=OSError('synthetic offline')):
            code, result = self.cli()
        self.assertEqual(code, 1)
        self.assertEqual(result['errorCode'], 'CHECK_DELIVERY_FAILED')
        self.assertEqual(self.cursor.read_bytes(), self.original)

    def test_collection_error_is_failure_even_when_error_delivery_fails(self):
        (self.home / 'state.db').unlink()
        with patch.object(sessions.urllib.request, 'urlopen', side_effect=OSError('synthetic offline')):
            code, result = self.cli()
        self.assertEqual(code, 1)
        self.assertEqual(result['errorCode'], 'SESSION_COLLECTION_FAILED')
        self.assertEqual(self.cursor.read_bytes(), self.original)
        self.assertFalse((self.home / 'state.db').exists())

    def test_sqlite_schema_error_emits_check_without_bot_id(self):
        with sqlite3.connect(self.home / 'state.db') as con:
            con.execute('DROP TABLE messages')
        code, _ = self.cli()
        self.assertEqual(code, 1)
        self.assertEqual(self.requests[0]['payload']['outcome'], 'collection_error')
        self.assertNotIn('botId', self.requests[0])
        self.assertEqual(self.cursor.read_bytes(), self.original)

    def test_dry_run_idle_and_error_never_send_or_mutate_cursor(self):
        code, _ = self.cli('--dry-run')
        self.assertEqual(code, 0)
        self.assertEqual(self.cursor.read_bytes(), self.original)
        self.cursor.unlink()
        code, _ = self.cli('--dry-run')
        self.assertEqual(code, 0)
        self.assertFalse(self.cursor.exists())
        (self.home / 'state.db').unlink()
        code, result = self.cli('--dry-run')
        self.assertEqual(code, 1)
        self.assertEqual(result['errorCode'], 'SESSION_COLLECTION_FAILED')
        self.assertFalse(self.cursor.exists())
        self.assertEqual(self.requests, [])

    def test_nonempty_snapshot_then_idle_keeps_snapshot_cursor(self):
        with sqlite3.connect(self.home / 'state.db') as con:
            con.execute("INSERT INTO sessions VALUES ('s', 'cli', 101)")
            con.executemany("INSERT INTO messages VALUES (?, 's', 'user', ?, 'synthetic')", [(2, 101), (3, 102)])
        code, result = self.cli('--chunk-size', '1')
        self.assertEqual(code, 0)
        self.assertEqual(result['messages'], 2)
        self.assertEqual([p['eventType'] for p in self.requests], ['bot_sessions_snapshot'] * 2)
        self.assertEqual([p['payload']['sessions']['chunkIndex'] for p in self.requests], [1, 2])
        committed = self.cursor.read_bytes()
        self.assertNotEqual(committed, self.original)
        self.requests.clear()
        code, _ = self.cli()
        self.assertEqual(code, 0)
        self.assertEqual(self.requests[0]['payload']['outcome'], 'no_new_messages')
        self.assertEqual(self.cursor.read_bytes(), committed)

    def test_collection_failure_reports_sanitized_error_and_preserves_cursor(self):
        self.cursor.write_bytes(b'broken token=synthetic-private')
        try:
            code, result = self.cli(bot_id='synthetic-bot')
        except SystemExit:
            self.fail('Collection errors must emit a sanitized check, not escape main')
        self.assertEqual(code, 1)
        self.assertEqual(result, {'ok': False, 'errorCode': 'SESSION_COLLECTION_FAILED'})
        self.assertEqual(len(self.requests), 1)
        check = self.requests[0]
        self.assertEqual(check['eventType'], 'bot_sessions_check')
        self.assertEqual(check['severity'], 'ERROR')
        self.assertEqual(check['botId'], 'synthetic-bot')
        self.assertEqual(check['payload'], {'version': 1, 'checkedAt': check['occurredAt'],
            'outcome': 'collection_error', 'errorCode': 'SESSION_COLLECTION_FAILED'})
        self.assertNotIn('synthetic-private', json.dumps(check))
        self.assertEqual(self.cursor.read_bytes(), b'broken token=synthetic-private')

    def test_unacknowledged_idle_fails_without_initializing_or_changing_cursor(self):
        for existing in (True, False):
            for ack in ({'ok': True}, {'erpImport': {'ok': False}},
                        {'erpImport': {'ok': True, 'skipped': True, 'reason': 'ERP_AUTH_MISSING'}}):
                with self.subTest(existing=existing, ack=ack):
                    if existing:
                        self.cursor.write_bytes(self.original)
                    else:
                        self.cursor.unlink(missing_ok=True)
                    self.ack = ack
                    code, result = self.cli()
                    self.assertEqual(code, 1)
                    self.assertFalse(result['ok'])
                    self.assertEqual(result['errorCode'], 'CHECK_DELIVERY_FAILED')
                    self.assertEqual(self.cursor.exists(), existing)
                    if existing:
                        self.assertEqual(self.cursor.read_bytes(), self.original)

    def test_idle_posts_real_check_without_rewriting_existing_cursor(self):
        code, result = self.cli()
        self.assertEqual(len(self.requests), 1)
        check = self.requests[0]
        self.assertEqual(check['eventType'], 'bot_sessions_check')
        self.assertEqual(check['severity'], 'INFO')
        self.assertEqual(check['payload'], {'version': 1, 'checkedAt': check['occurredAt'], 'outcome': 'no_new_messages'})
        self.assertNotIn('botId', check)
        self.assertNotIn('sessions', check['payload'])
        self.assertEqual(self.cursor.read_bytes(), self.original)
        self.assertEqual(code, 0)
        self.assertEqual(result['eventType'], 'bot_sessions_check')
        self.assertEqual(result['delivery'], 'accepted')
