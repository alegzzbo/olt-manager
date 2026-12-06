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
