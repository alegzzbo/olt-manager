import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from olt_profiles import find_vlan_by_name, parse_vlan_names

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


class VlanByNameTests(unittest.TestCase):
    def test_parse_blocks(self):
        self.assertEqual(parse_vlan_names(CFG), {1415: 'PPPOE', 1416: 'IPTV', 2000: 'pppoe'})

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


if __name__ == '__main__':
    unittest.main()
