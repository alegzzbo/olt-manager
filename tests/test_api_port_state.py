import tests  # noqa: F401  (герметичная среда: tests/__init__.py)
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
from olt_service.diag_cache import diag_cache
from routes.api_v1 import api_v1
import routes.diag  # noqa: F401


SAMPLE_STATE_CLI = """sh gpon onu state gpon-olt_1/2/9
OnuIndex   Admin State  OMCC State  Phase State  Channel
--------------------------------------------------------------
1/2/9:1    enable       enable      working      1(GPON)
1/2/9:2    enable       disable     OffLine      1(GPON)
1/2/9:3    enable       disable     LOS          1(GPON)
ONU Number: 3/3
"""

SAMPLE_BASEINFO_CLI = """show gpon onu baseinfo gpon-olt_1/2/9
OnuIndex         Type      Mode    AuthInfo         State
--------------------------------------------------------------
gpon-onu_1/2/9:1 ZTE-F660  sn      SN:ZTEGC1007AB1    ready
gpon-onu_1/2/9:2 ZTE-F660  sn      SN:ZTEGC1007AB2    ready
"""


class PortStateRegressionTests(unittest.TestCase):
    def setUp(self):
        diag_cache.clear()
        self.addCleanup(diag_cache.clear)
        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {'X-API-Key': 'test'}
        self.cfg = {
            'name': 'OLT_Test',
            'host': '192.0.2.10',
            'community': '',
            'prompt': '#',
            'vendor': 'zte',
            'cmds': {
                'onu_state': 'sh gpon onu state {olt_port}',
                'baseinfo': 'show gpon onu baseinfo {olt_port}',
            },
        }
        self.enterContext(patch('routes.api_v1._resolve_api_key', return_value={'role': 'user'}))
        self.enterContext(patch('olt_driver.get_olt_config', return_value=self.cfg))

    def test_port_state_cli_with_real_parser_and_phase_filter(self):
        with patch('olt_driver.olt_run', side_effect=[[SAMPLE_STATE_CLI], [SAMPLE_BASEINFO_CLI]]) as run_mock:
            response = self.client.get('/api/v1/port/OLT_Test/state?port=gpon-olt_1/2/9', headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertRegex(response.headers['X-Observed-At'], r'T\d\d:\d\d:\d\dZ$')
        self.assertEqual(run_mock.call_count, 2)

        data = response.json['data']
        self.assertEqual(data['olt'], 'OLT_Test')
        self.assertEqual(data['port'], 'gpon-olt_1/2/9')
        self.assertEqual(data['count'], len(data['states']))
        self.assertEqual(data['count'], 3)
        self.assertEqual([s['onu_addr'] for s in data['states']], [
            'gpon-onu_1/2/9:1', 'gpon-onu_1/2/9:2', 'gpon-onu_1/2/9:3',
        ])
        self.assertEqual([s['phase'] for s in data['states']], ['working', 'OffLine', 'LOS'])
        self.assertEqual([s['sn'] for s in data['states']], ['ZTEGC1007AB1', 'ZTEGC1007AB2', ''])

        with patch('olt_driver.olt_run', side_effect=[[SAMPLE_STATE_CLI], [SAMPLE_BASEINFO_CLI]]):
            filtered = self.client.get(
                '/api/v1/port/OLT_Test/state?port=gpon-olt_1/2/9&phase=offline',
                headers=self.headers,
            )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json['data']['count'], 1)
        self.assertEqual(filtered.json['data']['states'][0]['onu_addr'], 'gpon-onu_1/2/9:2')

        with patch('olt_driver.olt_run', side_effect=[[SAMPLE_STATE_CLI], [SAMPLE_BASEINFO_CLI]]):
            empty_phase = self.client.get(
                '/api/v1/port/OLT_Test/state?port=gpon-olt_1/2/9&phase=',
                headers=self.headers,
            )
        self.assertEqual(empty_phase.status_code, 200)
        self.assertEqual(empty_phase.json['data']['count'], 3)

    def test_port_state_snmp_first_and_baseinfo_fallback(self):
        snmp_rows = [{
            'idx': '1/2/9:1', 'admin': 'enable', 'omcc': '',
            'phase': 'working', 'channel': '', 'sn': 'ZTEGC1007AB1',
        }]
        with (
            patch('snmp_first.port_states', return_value=snmp_rows),
            patch('olt_driver.olt_run') as run_mock,
        ):
            response = self.client.get('/api/v1/port/OLT_Test/state?port=gpon-olt_1/2/9', headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertRegex(response.headers['X-Observed-At'], r'T\d\d:\d\d:\d\dZ$')
        run_mock.assert_not_called()
        self.assertEqual(response.json['data']['states'][0]['onu_addr'], 'gpon-onu_1/2/9:1')

        # When SNMP SN lookup returns empty, Telnet fallback must still query baseinfo
        diag_cache.clear()
        self.cfg['community'] = 'public'
        with (
            patch('snmp_first.port_states', return_value=None),
            patch('snmp.get_port_onus_snmp_sync', return_value=[]),
            patch('olt_driver.olt_run', side_effect=[[SAMPLE_STATE_CLI], [SAMPLE_BASEINFO_CLI]]) as run_mock,
        ):
            response = self.client.get('/api/v1/port/OLT_Test/state?port=gpon-olt_1/2/9', headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(response.json['data']['states'][0]['sn'], 'ZTEGC1007AB1')

    def test_port_state_empty_port_returns_200(self):
        empty_outputs = [
            'sh gpon onu state gpon-olt_1/2/9\n%Code 32302-GPON: No related information to show.\n',
            'OnuIndex   Admin State  OMCC State  Phase State  Channel\n---\nONU Number: 0/0\n',
        ]
        for raw in empty_outputs:
            diag_cache.clear()
            with patch('olt_driver.olt_run', return_value=[raw]) as run_mock:
                response = self.client.get('/api/v1/port/OLT_Test/state?port=gpon-olt_1/2/9', headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['data']['states'], [])
            self.assertEqual(response.json['data']['count'], 0)
            self.assertRegex(response.headers['X-Observed-At'], r'T\d\d:\d\d:\d\dZ$')
            self.assertEqual(run_mock.call_count, 1)

    def test_port_state_cli_error_and_unexpected_output_fail_diagnosably(self):
        bad_outputs = [
            '',
            '%Error 20101: Invalid input detected at ^ marker.',
            '%Code 12345-GPON: Unknown port error.',
            'sh gpon onu state gpon-olt_1/2/9\nUnexpected banner without ONU table\n',
            'OnuIndex   Admin State  OMCC State  Phase State  Channel\n---\n1/2/9:1 broken_row\n',
        ]
        for raw in bad_outputs:
            diag_cache.clear()
            with patch('olt_driver.olt_run', return_value=[raw]):
                response = self.client.get('/api/v1/port/OLT_Test/state?port=gpon-olt_1/2/9', headers=self.headers)
            self.assertEqual(response.status_code, 502)
            self.assertFalse(response.json['ok'])
            self.assertNotEqual(response.json['error'], 'Internal server error')
            self.assertNotIn('X-Observed-At', response.headers)

    def test_port_state_invalid_port_and_unknown_olt(self):
        bad_port = self.client.get('/api/v1/port/OLT_Test/state?port=bad', headers=self.headers)
        self.assertEqual(bad_port.status_code, 400)
        self.assertNotIn('X-Observed-At', bad_port.headers)

        with patch('olt_driver.get_olt_config', side_effect=ValueError('unknown')):
            missing_olt = self.client.get('/api/v1/port/Missing/state?port=gpon-olt_1/2/9', headers=self.headers)
        self.assertEqual(missing_olt.status_code, 404)
        self.assertNotIn('X-Observed-At', missing_olt.headers)

    def test_olt_state_includes_onu_addr_and_observed_header(self):
        rows = [{'idx': '1/2/9:1', 'admin': 'enable', 'omcc': '', 'phase': 'working', 'channel': '', 'sn': 'ZTEGC1'}]
        with patch('routes.diag._olt_states_any', return_value=rows):
            response = self.client.get('/api/v1/olt/OLT_Test/state', headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertRegex(response.headers['X-Observed-At'], r'T\d\d:\d\d:\d\dZ$')
        self.assertEqual(response.json['data']['count'], 1)
        self.assertEqual(response.json['data']['summary'], {'working': 1})
        self.assertEqual(response.json['data']['states'][0]['onu_addr'], 'gpon-onu_1/2/9:1')


if __name__ == '__main__':
    unittest.main()
