import tests  # noqa: F401  (герметичная среда: tests/__init__.py)
import importlib.machinery
import importlib.util
import json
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
from olt_profiles import _fetch_oxd_config, find_vlan_by_name, parse_vlan_names, vlan_by_name

CFG = """hostname OLT-C620
vlan 1415
  name PPPOE
$
vlan 1416
  name IPTV
$
interface vport-1/1/1.1:1
  name PPPOE
  service-port 1 user-vlan untagged vlan 1415
$
vlan 2000
  name pppoe
$
"""


class _FakeResp:
    def __init__(self, body: str):
        self._data = body.encode('utf-8')

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class VlanByNameTests(unittest.TestCase):
    def setUp(self):
        olt_profiles._vlan_cache.clear()
        olt_profiles._oxd_nodes_cache.clear()

    def test_parse_blocks(self):
        self.assertEqual(parse_vlan_names(CFG), {1415: 'PPPOE', 1416: 'IPTV', 2000: 'pppoe'})

    def test_indented_vlan_block(self):
        indented = "  vlan 1415\n    name PPPOE\n  $\n"
        self.assertEqual(find_vlan_by_name(indented, 'PPPOE'), [1415])

    def test_name_outside_vlan_block_ignored(self):
        self.assertNotIn(1, parse_vlan_names(CFG))
        self.assertEqual(find_vlan_by_name(CFG, 'iptv'), [1416])

    def test_case_insensitive_and_multiple(self):
        self.assertEqual(find_vlan_by_name(CFG, 'PPPOE'), [1415, 2000])

    def test_not_found(self):
        self.assertEqual(find_vlan_by_name(CFG, 'NOPE'), [])
        self.assertEqual(find_vlan_by_name('', 'PPPOE'), [])

    def test_table_fallback(self):
        raw = "VlanId  Name\n1415    PPPOE   untagged\n1416    IPTV\n"
        self.assertEqual(find_vlan_by_name(raw, 'PPPOE'), [1415])
        raw_status = "VLAN  Status   Name\n1415  Static   PPPOE\n1416  Static   IPTV\n"
        self.assertEqual(find_vlan_by_name(raw_status, 'PPPOE'), [1415])

    def test_fetch_oxd_config_resolves_node_and_group(self):
        settings = {
            'oxidized': {'url': 'http://oxd.local:8888'},
            'olts': [{'name': 'OLT_Gubernsky_MKD', 'host': '10.5.0.59', 'vendor': 'zte_c620', 'aliases': []}],
        }
        seen_urls = []

        def fake_urlopen(req, timeout=10):
            seen_urls.append(req.full_url)
            if req.full_url.endswith('/nodes.json'):
                return _FakeResp(json.dumps([
                    {'name': 'OLT-Gubernsky-MKD', 'group': 'zte', 'ip': '10.5.0.59'},
                ]))
            if req.full_url.endswith('/node/fetch/zte/OLT-Gubernsky-MKD'):
                return _FakeResp(CFG)
            raise OSError('unexpected url: ' + req.full_url)

        with patch('db.load_settings', return_value=settings), \
             patch('db.get_db', side_effect=RuntimeError('no db')), \
             patch('olt_driver.load_settings_with_version', return_value=(settings, 1)), \
             patch('olt_driver.settings_version', return_value=1), \
             patch('urlguard.safe_urlopen', side_effect=fake_urlopen):
            raw = _fetch_oxd_config('OLT_Gubernsky_MKD')

        self.assertIn('vlan 1415', raw)
        self.assertIn('http://oxd.local:8888/node/fetch/zte/OLT-Gubernsky-MKD', seen_urls)

    def test_vlan_by_name_telnet_fallback_tries_next_cmd(self):
        cfg = {'name': 'OLT_C620', 'host': '10.5.0.59', 'vendor': 'zte_c620', 'prompt': '#'}
        with patch('olt_profiles._fetch_oxd_config', return_value=''), \
             patch('olt_driver.get_olt_config', return_value=cfg), \
             patch('olt_driver.olt_run', side_effect=[
                 ['%Error 140301 Ambiguous command'],
                 ['VlanId  Status  Name\n1415    Static  PPPOE\n'],
             ]) as run_mock:
            vlan, src = vlan_by_name('OLT_C620', 'PPPOE', ('show running-config-vlan', 'show vlan'))

        self.assertEqual((vlan, src), ('1415', 'telnet'))
        self.assertEqual(run_mock.call_count, 2)


if __name__ == '__main__':
    unittest.main()
