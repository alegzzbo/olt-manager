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
from routes.diag import diag_bp


class DiagVportEditTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(diag_bp)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess['user'] = 'tester'
        self.c620_cfg = {
            'name': 'OLT_C620',
            'host': '192.0.2.20',
            'vendor': 'zte_c620',
            'prompt': '#',
            'cmds': {
                'conf_t': 'conf t',
                'write': 'write',
                'run_onu': 'show running-config-interface {onu}',
                'run_vport': 'show running-config-interface {vport}',
            },
        }
        self.c320_cfg = {
            'name': 'OLT_C320',
            'host': '192.0.2.10',
            'vendor': 'zte',
            'prompt': '#',
            'cmds': {
                'conf_t': 'conf t',
                'write': 'write',
            },
        }
        self.enterContext(patch('logger.audit'))

    def test_onu_config_c620_loads_vport_and_supports_vport_idx(self):
        onu_raw = 'interface gpon-onu_1/2/3:5\n  sn-bind enable sn\n$\npon-onu-mng gpon-onu_1/2/3:5\n$\n'
        vport_raw = 'interface vport-1/2/3.5:2\n  service-port 1 user-vlan 1415 vlan 1415\n$'
        with (
            patch('olt_driver.get_olt_config', return_value=self.c620_cfg),
            patch('olt_driver.olt_run', return_value=[onu_raw, vport_raw]) as run_mock,
        ):
            resp = self.client.post('/api/diag/onu_config', json={
                'olt': 'OLT_C620',
                'onu_addr': 'gpon_onu-1/2/3:5',
                'vport_idx': 2,
            })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json['is_c620'])
        self.assertEqual(resp.json['vport'], 'vport-1/2/3.5:2')
        self.assertEqual(resp.json['vport_idx'], 2)
        self.assertIn('interface vport-1/2/3.5:2', resp.json['raw'])
        cmds = run_mock.call_args[0][1]
        self.assertEqual(cmds, [
            ('show running-config-interface gpon-onu_1/2/3:5', '#'),
            ('show running-config-interface vport-1/2/3.5:2', '#'),
        ])

    def test_apply_cfg_c620_vport_only_and_with_write(self):
        with (
            patch('olt_driver.get_olt_config', return_value=self.c620_cfg),
            patch('olt_driver.olt_run_write', return_value=['ok']) as write_mock,
        ):
            resp = self.client.post('/api/diag/apply_cfg', json={
                'olt': 'OLT_C620',
                'onu_addr': 'gpon-onu_1/2/3:5',
                'vport_cmds': 'service-port 1 user-vlan untagged vlan 1415\nport-identification operator-profile service-port 1 POINT',
                'vport_idx': 2,
                'do_write': True,
            })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json['ok'])
        self.assertEqual(resp.json['vport'], 'vport-1/2/3.5:2')
        sent_cmds = write_mock.call_args[0][1]
        self.assertEqual(sent_cmds, [
            ('conf t', '#'),
            ('interface vport-1/2/3.5:2', '#'),
            ('service-port 1 user-vlan untagged vlan 1415', '#'),
            ('port-identification operator-profile service-port 1 POINT', '#'),
            ('!', '#'),
            ('exit', '#'),
            ('write', '#'),
        ])

    def test_apply_cfg_c620_all_sections_order(self):
        with (
            patch('olt_driver.get_olt_config', return_value=self.c620_cfg),
            patch('olt_driver.olt_run_write', return_value=['ok']) as run_mock,
        ):
            resp = self.client.post('/api/diag/apply_cfg', json={
                'olt': 'OLT_C620',
                'onu_addr': 'gpon-onu_1/2/3:5',
                'iface_cmds': 'description test',
                'vport_cmds': 'service-port 1 user-vlan 100 vlan 100',
                'pon_mng_cmds': 'service INET gemport 1 vlan 100',
                'do_write': False,
            })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(run_mock.call_args.kwargs.get('checked'))
        sent_cmds = run_mock.call_args[0][1]
        self.assertEqual(sent_cmds, [
            ('conf t', '#'),
            ('interface gpon-onu_1/2/3:5', '#'),
            ('description test', '#'),
            ('!', '#'),
            ('interface vport-1/2/3.5:1', '#'),
            ('service-port 1 user-vlan 100 vlan 100', '#'),
            ('!', '#'),
            ('pon-onu-mng gpon-onu_1/2/3:5', '#'),
            ('service INET gemport 1 vlan 100', '#'),
            ('!', '#'),
            ('exit', '#'),
        ])

    def test_apply_cfg_vport_validation_errors(self):
        with patch('olt_driver.get_olt_config', return_value=self.c320_cfg):
            non_c620 = self.client.post('/api/diag/apply_cfg', json={
                'olt': 'OLT_C320',
                'onu_addr': 'gpon-onu_1/2/3:5',
                'vport_cmds': 'service-port 1 user-vlan 100 vlan 100',
            })
        self.assertEqual(non_c620.status_code, 400)

        for bad_idx in (0, 65, 'abc'):
            bad = self.client.post('/api/diag/apply_cfg', json={
                'olt': 'OLT_C620',
                'onu_addr': 'gpon-onu_1/2/3:5',
                'vport_cmds': 'service-port 1 user-vlan 100 vlan 100',
                'vport_idx': bad_idx,
            })
            self.assertEqual(bad.status_code, 400)

        empty = self.client.post('/api/diag/apply_cfg', json={
            'olt': 'OLT_C620',
            'onu_addr': 'gpon-onu_1/2/3:5',
        })
        self.assertEqual(empty.status_code, 400)


if __name__ == '__main__':
    unittest.main()
