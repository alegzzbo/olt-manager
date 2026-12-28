import tests  # noqa: F401  (герметичная среда: tests/__init__.py)
import importlib.machinery
import importlib.util
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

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

import olt_profiles
from olt_profiles import get_profiles_cached, parse_oxd_profiles, usable_profile_names


C320_CFG = """hostname OLT_Venukovo_MKD
pon
  onu-type CDATA gpon description CDATA
  onu-type ZTEG-F620G gpon description F620G
  onu-profile gpon remote CDATA-bridge
    service INET gemport 1 vlan 1411
    loop-detect ethuni eth_0/1 enable
    vlan port eth_0/1 mode hybrid def-vlan 1411
  !
!
"""

C320_TOPLEVEL_CFG = """hostname OLT_Venukovo_MKD
pon
  onu-type CDATA gpon description CDATA
!
onu-profile gpon remote CDATA-bridge
  service INET gemport 1 vlan 1411
  loop-detect ethuni eth_0/1 enable
  vlan port eth_0/1 mode hybrid def-vlan 1411
!
"""

C620_CFG = """hostname OLT_Gubernsky_MKD
vlan 1415
  name PPPOE
$
pon
  onu-type 1ETH-bridge gpon
  onu-type 4ETH-bridge gpon
  onu-profile gpon service 1ETH-bridge
    service 1 gemport 1 vlan-untagged
  $
$
interface gpon_olt-1/1/1
  onu 1 type 1ETH-bridge sn GPON506D495D
$
"""


class RegProfilesTests(unittest.TestCase):
    def test_manual_vlan_simple_profile_survives_rpc_and_vendor_defaults(self):
        from olt_rpc.operations import _validate_register
        from routes import reg
        from validators import parse_reg_register, ValidationError

        payload = dict(olt='OLT-A', olt_port='gpon-olt_1/2/3', lead=4,
                       sn='GPON12345678', vlan='201', type='1ETH-bridge')
        with self.assertRaises(ValidationError):
            parse_reg_register(dict(payload, simple_profile='false'))
        self.enterContext(patch.object(reg, '_c620_mapped_types', return_value={'1ETH-bridge'}))
        self.enterContext(patch.object(reg, 'olt_run', return_value=['']))
        write = self.enterContext(patch.object(reg, 'olt_run_write', return_value=['OK']))
        self.enterContext(patch.object(reg, '_start_signal_poll_bg'))
        self.enterContext(patch.object(reg, 'audit'))
        self.enterContext(patch('db.db_conn'))
        self.enterContext(patch('db.execute'))
        self.enterContext(patch('connection_manager.cm'))
        for vendor, simple, replace in [('zte', True, False), ('zte_c620', True, True),
                                         ('zte_c620', False, False)]:
            with self.subTest(vendor=vendor, simple=simple):
                cfg = dict(vendor=vendor, prompt='#', cmds={'conf_t': 'conf t', 'write': 'write'})
                request = dict(payload, replace=replace)
                if simple:
                    request.update(simple_profile=True, service_profile='old-profile')
                params = parse_reg_register(request)
                data, _, user = _validate_register(dict(params, user='tester', operation_id='test-reg-1'))
                with patch.object(reg, 'get_olt_config', return_value=cfg):
                    body, code = reg._do_register(data, user)
                self.assertEqual(code, 200, body)
                commands = [c for c, _ in write.call_args_list[-2].args[1]]
                self.assertEqual(body['service_profile'], '' if simple else '1ETH-bridge')
                self.assertEqual('no onu 4' in commands, replace)
                if vendor == 'zte':
                    self.assertIn('onu 4 profile line simple', commands)
                    self.assertIn('service INET gemport 1 vlan 201', commands)
                    self.assertFalse(any(' remote ' in c for c in commands))
                else:
                    self.assertIn('bind-onu 4 profile line GPON', commands)
                    self.assertIn('interface vport-1/2/3.4:1', commands)
                    self.assertIn('service-port 1 user-vlan untagged vlan 201', commands)
                    self.assertIn('port-identification operator-profile service-port 1 POINT', commands)
                    self.assertEqual(any(c.startswith('bind-onu 4 profile service ') for c in commands),
                                     not simple)

    def test_c320_parse_oxd_profiles_ignores_onu_type_and_handles_indent(self):
        for cfg_text in (C320_CFG, C320_TOPLEVEL_CFG):
            parsed = parse_oxd_profiles(cfg_text)
            self.assertEqual(parsed, {'CDATA-bridge': {'vlan': '1411'}})

    def test_c320_without_remote_profiles_does_not_return_onu_types(self):
        cfg_text = "pon\n  onu-type CDATA gpon\n  onu-type ZTE-F660 gpon\n!\n"
        self.assertEqual(parse_oxd_profiles(cfg_text), {})

    def test_c620_parse_oxd_profiles_keeps_service_and_type(self):
        parsed = parse_oxd_profiles(C620_CFG)
        self.assertEqual(parsed['1ETH-bridge'], {'vlan': ''})
        self.assertEqual(parsed['4ETH-bridge'], {'vlan': '@type'})

    def test_usable_profile_names_filters_type_for_c320(self):
        stale_oxd = {'CDATA': {'vlan': '', 'kind': 'type'}, 'CDATA-bridge': {'vlan': '1411', 'kind': 'service'}}
        self.assertEqual(usable_profile_names(stale_oxd, is_c620=False), ['CDATA-bridge'])
        self.assertEqual(usable_profile_names(stale_oxd, is_c620=True), ['CDATA', 'CDATA-bridge'])

    def test_get_profiles_cached_refreshes_stale_type_rows_on_non_c620(self):
        stale = {'CDATA': {'vlan': '', 'kind': 'type'}}
        cfg = {'name': 'OLT_Venukovo_MKD', 'host': '10.5.0.10', 'vendor': 'zte'}
        with patch('olt_profiles._olt_in_oxidized', return_value=True), \
             patch('olt_driver.get_olt_config', return_value=cfg), \
             patch('olt_profiles.load_profiles_from_db', return_value=stale), \
             patch('olt_profiles._fetch_oxd_config', return_value=C320_CFG), \
             patch('olt_profiles.save_profiles_to_db') as save_mock:
            res = get_profiles_cached('OLT_Venukovo_MKD')

        self.assertEqual(res, {'CDATA-bridge': {'vlan': '1411', 'kind': 'service'}})
        save_mock.assert_called_once_with('OLT_Venukovo_MKD', {'CDATA-bridge': {'vlan': '1411'}})

    def test_reg_parse_profiles_and_detect_c320_cdata_bridge_and_c620_vlan(self):
        import routes.reg as reg_mod

        self.assertEqual(reg_mod._parse_profiles("Profile name\n----\nCDATA-bridge\n"), ['CDATA-bridge'])
        self.assertEqual(reg_mod._parse_profiles("Profile name: CDATA-bridge\nProfile name:\nOLT#"), ['CDATA-bridge'])
        self.assertEqual(reg_mod._parse_profiles("%Error 140301 Ambiguous\n"), [])

        c320_cfg = {'name': 'OLT_Venukovo_MKD', 'host': '10.5.0.10', 'vendor': 'zte', 'prompt': '#'}
        remote_cfg_out = (
            "  service INET gemport 1 vlan 1411\n"
            "  loop-detect ethuni eth_0/1 enable\n"
            "  vlan port eth_0/1 mode hybrid def-vlan 1411\n"
        )
        with patch.object(reg_mod, 'get_olt_config', return_value=c320_cfg), \
             patch.object(reg_mod, '_get_profiles_cached', return_value={}), \
             patch.object(reg_mod, 'olt_run', side_effect=[
                 ['Profile name: CDATA-bridge\n'],
                 [remote_cfg_out],
             ]):
            det = reg_mod._detect_core('OLT_Venukovo_MKD', 'GPON12345678')

        self.assertEqual(det['profiles'], ['CDATA-bridge'])
        self.assertEqual(det['service_profile'], 'CDATA-bridge')
        self.assertEqual(det['vlan'], '1411')

        olt_profiles._vlan_cache.clear()
        c620_cfg = {'name': 'OLT_Gubernsky_MKD', 'host': '10.5.0.59', 'vendor': 'zte_c620', 'prompt': '#'}
        with patch.object(reg_mod, 'get_olt_config', return_value=c620_cfg), \
             patch.object(reg_mod, '_get_profiles_cached', return_value={'1ETH-bridge': {'vlan': '', 'kind': 'service'}}), \
             patch('db.load_settings', return_value={'reg_vlan_name': 'PPPOE'}), \
             patch('olt_profiles._fetch_oxd_config', return_value=C620_CFG):
            det_c620 = reg_mod._detect_core('OLT_Gubernsky_MKD', 'GPON506D495D')

        self.assertEqual(det_c620['vlan'], '1415')
        self.assertEqual(det_c620['vlan_source'], 'oxidized')
        self.assertEqual(det_c620['service_profile'], '1ETH-bridge')

    def test_match_service_profile_prefers_cdata_then_cdata_bridge(self):
        import routes.reg as reg_mod

        self.assertEqual(
            reg_mod._match_service_profile('GPON12345678', ['CDATA-4ETH', 'CDATA-bridge', 'CDATA']),
            'CDATA',
        )
        self.assertEqual(
            reg_mod._match_service_profile('GPON12345678', ['CDATA-4ETH', 'CDATA-bridge']),
            'CDATA-bridge',
        )
        self.assertEqual(
            reg_mod._match_service_profile('ALCL12345678', ['CDATA-4ETH', 'CDATA-bridge']),
            'CDATA-bridge',
        )
        self.assertEqual(
            reg_mod._match_service_profile('GPON12345678', ['CDATA-router', 'ZTE-F660']),
            'CDATA-router',
        )
        self.assertEqual(
            reg_mod._match_service_profile('ZTEGC1234567', ['ZTE-F620G', 'CDATA-bridge']),
            'ZTE-F620G',
        )


if __name__ == '__main__':
    unittest.main()
