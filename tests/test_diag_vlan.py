import tests  # noqa: F401
import asyncio
import os
import unittest
from unittest.mock import patch

from flask import Flask

from connection_manager import _prompt_hit
from olt_rpc.diag_extra import olt_vlan
from parsers import OltOutputError, parse_vlan_info
from routes.diag import diag_bp


C320 = """OLT_C320#show vlan 1
vlanid          :1
name            :VLAN0001
description     :N/A
vlan connect    :disable
port(untagged):
  gpon-onu_1/1/2:1-3,5-9:1
  gpon-onu_1/1/3:9:1,4:1-6:1,6:1:1

port(tagged):
  gei_1/3/1,3  xgei_1/3/2
  sg1
OLT_C320#"""

C620 = """vlanid          :1415
name            :PPPOE
description     :N/A
forwarding-mode :vlan-mac
status          :OK
cos copy-to-inner :N/A
port(untagged):
port(tagged):
  vport-1/1/1.3-5,7-8:1,2.2-3:1,3.1:1
  vport-1/2/11.11-12:1
  xgei-1/4/1
  xgei-1/5/1
  sg1"""


class VlanDiagnosticTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(diag_bp)
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session['user'] = 'tester'
        self.enterContext(patch.dict(os.environ, OLT_CONNECTION_OWNER='flask',
                                     OLT_RPC_DIAGNOSTICS_EXTRA='0'))
        self.enterContext(patch('db.load_settings', return_value={}))
        self.enterContext(patch('routes.diag.get_olt_config', return_value={'host': '192.0.2.1'}))
        self.probe = self.enterContext(patch('connection_manager.host_is_down', return_value=None))
        self.cfg = self.enterContext(patch('olt_driver.get_olt_config'))
        self.olt_run = self.enterContext(patch('olt_driver.olt_run'))

    def test_requires_login(self):
        response = self.client.application.test_client().post(
            '/api/diag/olt_vlan', json={'olt': 'OLT', 'vlan': 1})
        self.assertEqual(response.status_code, 401)
        self.olt_run.assert_not_called()

    def test_c320_lookup_and_prompt(self):
        self.cfg.return_value = {'vendor': 'zte', 'prompt': '#'}
        self.olt_run.return_value = [C320]
        r = self.client.post('/api/diag/olt_vlan', json={'olt': 'OLT_C320', 'vlan': '0001'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.olt_run.call_args.args[1], [('show vlan 1', '#')])
        self.assertEqual(r.json['fields']['vlan connect'], 'disable')
        self.assertEqual(r.json['untagged'], ['gpon-onu_1/1/2:1-3,5-9:1', 'gpon-onu_1/1/3:9:1,4:1-6:1,6:1:1'])
        self.assertEqual(r.json['tagged'], ['gei_1/3/1,3  xgei_1/3/2', 'sg1'])
        self.assertFalse(_prompt_hit(C320.split('port(tagged)')[0].encode(), b'#'))
        self.assertTrue(_prompt_hit(C320.encode(), b'#'))

    def test_c620_rpc_preserves_vports_and_empty_section(self):
        self.cfg.return_value = {'vendor': 'zte_c620', 'prompt': 'OLT_C620#'}
        self.olt_run.return_value = [C620]
        data = asyncio.run(olt_vlan({'olt': 'OLT_C620', 'vlan': 1415}))
        self.assertEqual(self.olt_run.call_args.args[1], [('show vlan 1415', 'OLT_C620#')])
        self.assertEqual(data['fields']['name'], 'PPPOE')
        self.assertEqual(data['fields']['cos copy-to-inner'], 'N/A')
        self.assertEqual(data['untagged'], [])
        self.assertEqual(data['tagged'][0], 'vport-1/1/1.3-5,7-8:1,2.2-3:1,3.1:1')
        self.assertEqual(data['tagged'][-3:], ['xgei-1/4/1', 'xgei-1/5/1', 'sg1'])
        self.assertEqual(data['raw'], C620)

    def test_invalid_vlan_rejected_before_command(self):
        for value in (0, 4095, True, 1.5, None, '1\nshow clock', '1-3'):
            with self.subTest(value=value):
                body = {'olt': 'OLT', 'vlan': value}
                self.assertEqual(self.client.post('/api/diag/olt_vlan', json=body).status_code, 400)
                with self.assertRaises(ValueError):
                    asyncio.run(olt_vlan(body))
        self.olt_run.assert_not_called()

    def test_service_owner_uses_only_rpc(self):
        with patch.dict(os.environ, OLT_CONNECTION_OWNER='service', OLT_RPC_TOKEN='t' * 40), \
             patch('olt_rpc.adapter.OltReadOnlyRpcAdapter._call') as call:
            body = {'olt': 'OLT', 'vlan': 1415}
            call.return_value = parse_vlan_info(C620, 1415)
            self.assertEqual(self.client.post('/api/diag/olt_vlan', json=body).json, call.return_value)
            call.assert_called_once_with('diagnostics.olt_vlan', body, timeout=30.0)
            call.side_effect = RuntimeError('service unavailable')
            self.assertEqual(self.client.post('/api/diag/olt_vlan', json=body).status_code, 503)
        self.olt_run.assert_not_called()
        self.probe.assert_not_called()

    def test_not_found_is_distinct_from_failed_or_mismatched_response(self):
        self.assertFalse(parse_vlan_info('%Error: VLAN does not exist', 42)['found'])
        for raw in ('', 'ERROR: Timeout', C320):
            with self.assertRaises(OltOutputError):
                parse_vlan_info(raw, 42)
