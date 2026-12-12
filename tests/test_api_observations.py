import tests  # noqa: F401  (герметичная среда: tests/__init__.py)
import asyncio
import importlib.machinery
import importlib.util
import os
import sys
import unittest
from unittest.mock import patch

if 'config' not in sys.modules:
    try:
        import config  # noqa: F401
    except ModuleNotFoundError:
        _cfg_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'config.py.example')
        _loader = importlib.machinery.SourceFileLoader('config', _cfg_path)
        _spec = importlib.util.spec_from_loader('config', _loader)
        _mod = importlib.util.module_from_spec(_spec)
        _loader.exec_module(_mod)
        sys.modules['config'] = _mod

from flask import Flask
from routes.api_v1 import api_v1, last_offline_at
import snmp


class ObservationTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {'X-API-Key': 'test'}
        self.enterContext(patch('routes.api_v1._resolve_api_key', return_value={'role': 'user'}))
        self.enterContext(patch(
            'olt_driver.get_olt_config',
            return_value={'name': 'test', 'host': 'localhost', 'community': 'test', 'prompt': '#', 'vendor': 'zte'},
        ))

    def test_ports_empty_sorted_and_errors(self):
        sample_ports = [
            {'id': 'gpon-olt_1/2/9', 'name': 'gpon-olt_1/2/9', 'ifindex': 268503040},
            {'id': 'gpon-olt_1/2/10', 'name': 'gpon-olt_1/2/10', 'ifindex': 268503296},
        ]
        with patch('snmp.get_gpon_ports_sync', return_value=[]) as poll:
            url = '/api/v1/olt/test/ports'
            response = self.client.get(url, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['data']['ports'], [])
            self.assertEqual(response.json['data']['count'], 0)
            self.assertRegex(response.headers['X-Observed-At'], r'T\d\d:\d\d:\d\dZ$')

            poll.return_value = sample_ports
            response = self.client.get(url, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['data']['count'], 2)
            self.assertEqual(response.json['data']['ports'], sample_ports)
            self.assertRegex(response.headers['X-Observed-At'], r'T\d\d:\d\d:\d\dZ$')

            poll.side_effect = TimeoutError
            response = self.client.get(url, headers=self.headers)
            self.assertEqual(response.status_code, 504)
            self.assertNotIn('X-Observed-At', response.headers)

        with patch('olt_driver.get_olt_config', return_value={'host': 'localhost', 'community': ''}):
            response = self.client.get('/api/v1/olt/test/ports', headers=self.headers)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn('X-Observed-At', response.headers)

        with patch('olt_driver.get_olt_config', side_effect=ValueError('not found')):
            response = self.client.get('/api/v1/olt/missing/ports', headers=self.headers)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn('X-Observed-At', response.headers)

    def test_get_gpon_ports_discovery_and_sorting(self):
        rows = [
            ('1.3.6.1.2.1.2.2.1.2.268503296', b'gpon_olt-1/2/10'),
            ('1.3.6.1.2.1.2.2.1.2.100', 'gei_1/1/1'),
            ('1.3.6.1.2.1.2.2.1.2.268501248', b'gpon-olt_1/2/2'),
        ]

        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def getbulk(self, oid):
                for item in rows:
                    yield item

        with patch('snmp._session', return_value=FakeSession()):
            ports = asyncio.run(snmp.get_gpon_ports('127.0.0.1', 'public'))
        self.assertEqual(ports, [
            {'id': 'gpon-olt_1/2/2', 'name': 'gpon-olt_1/2/2', 'ifindex': 268501248},
            {'id': 'gpon-olt_1/2/10', 'name': 'gpon-olt_1/2/10', 'ifindex': 268503296},
        ])

    def test_event_history(self):
        history = [
            {'OfflineTime': '2026-11-30 23:04:51+03:00'},
            {'OfflineTime': '0000-00-00 00:00:00'},
        ]
        self.assertEqual(last_offline_at(history), '2026-11-30T23:04:51+03:00')
        self.assertEqual(
            last_offline_at([{'OfflineTime': '2026-11-30T20:04:51Z'}]),
            '2026-11-30T20:04:51+00:00',
        )
        self.assertIsNone(last_offline_at([{'OfflineTime': '2026-11-30 23:04:51'}]))
        self.assertIsNone(last_offline_at([{'OfflineTime': 'not-a-date'}]))
        self.assertIsNone(last_offline_at([]))

    def test_details_aliases_snmp_first_and_error(self):
        detail_raw = (
            'Phase state: working\n'
            '1   2026-11-30 22:00:00+03:00   2026-11-30 23:04:51+03:00   DyingGasp\n'
        )
        with (
            patch('olt_driver.olt_run', return_value=[detail_raw]),
            patch('olt_driver.cmd', return_value='show'),
            patch('snmp_first.onu_signals', return_value={'onu_rx': -20.5}),
            patch('snmp_first.onu_macs', return_value=[]),
        ):
            for url in ('/api/v1/onu/info?olt=test&onu=gpon-onu_1/2/9:70', '/api/v1/onu/test/gpon-onu_1/2/9:70'):
                response = self.client.get(url, headers=self.headers)
                self.assertEqual(response.status_code, 200)
                self.assertRegex(response.headers['X-Observed-At'], r'T\d\d:\d\d:\d\dZ$')
                self.assertEqual(response.json['data']['last_offline_at'], '2026-11-30T23:04:51+03:00')
                self.assertEqual(response.json['data']['signals'], {'onu_rx': -20.5})

        with (
            patch('olt_driver.olt_run', return_value=['%Error 20101: Invalid input']),
            patch('olt_driver.cmd', return_value='show'),
        ):
            response = self.client.get('/api/v1/onu/info?olt=test&onu=gpon-onu_1/2/9:70', headers=self.headers)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn('X-Observed-At', response.headers)


if __name__ == '__main__':
    unittest.main()
