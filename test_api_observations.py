import unittest
from unittest.mock import patch

from flask import Flask

from routes.api_v1 import api_v1, last_offline_at


class ObservationTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {'X-API-Key': 'test'}
        self.enterContext(patch('routes.api_v1._resolve_api_key', return_value={'role': 'user'}))
        self.enterContext(patch('olt_driver.get_olt_config', return_value={'host': 'localhost', 'community': 'test', 'prompt': '#'}))

    def test_ports_empty_and_timeout(self):
        with patch('snmp.get_gpon_ports_sync', return_value=[]) as poll:
            url = '/api/v1/olt/test/ports'
            response = self.client.get(url, headers=self.headers)
            self.assertEqual(response.json['data']['ports'], [])
            self.assertRegex(response.headers['X-Observed-At'], r'T\d\d:\d\d:\d\dZ$')
            poll.side_effect = TimeoutError
            response = self.client.get(url, headers=self.headers)
            self.assertEqual(response.status_code, 504)
            self.assertNotIn('X-Observed-At', response.headers)

    def test_event_history(self):
        history = [{'OfflineTime': '2026-11-30 23:04:51+03:00'}, {'OfflineTime': '0000-00-00 00:00:00'}]
        self.assertEqual(last_offline_at(history), '2026-11-30T23:04:51+03:00')
        self.assertIsNone(last_offline_at([{'OfflineTime': '2026-11-30 23:04:51'}]))
        self.assertIsNone(last_offline_at([]))

    def test_details_aliases(self):
        with patch('olt_driver.olt_run', return_value=['Phase state: working', '', '']), patch('olt_driver.cmd', return_value='show'):
            for url in ('/api/v1/onu/info?olt=test&onu=gpon-onu_1/2/9:70', '/api/v1/onu/test/gpon-onu_1/2/9:70'):
                response = self.client.get(url, headers=self.headers)
                self.assertEqual(response.status_code, 200)
                self.assertIn('X-Observed-At', response.headers)
                self.assertIsNone(response.json['data']['last_offline_at'])

    def test_port_state_success_header(self):
        # The port parser is supplied by the independent state endpoint change.
        with patch('parsers.parse_onu_states', create=True, return_value=[]), patch('olt_driver.cmd', return_value='show'), patch('olt_driver.olt_run', return_value=['']):
            response = self.client.get('/api/v1/port/test/state?port=gpon-olt_1/2/9', headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertIn('X-Observed-At', response.headers)
