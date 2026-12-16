import asyncio
import unittest
from unittest.mock import patch

from olt_rpc_reg import (
    _parse_remote_profiles, _extract_profile_vlan, profiles,
    vlan_from_profile, detect,
)


class Delta4D5BTests(unittest.TestCase):
    def test_remote_profile_parser_preserves_names_and_skips_noise(self):
        raw = """Profile name: CDATA-bridge
ZTE-F620G description
%Error: unsupported
profile header
Total 2 profiles
"""
        self.assertEqual(_parse_remote_profiles(raw), ["CDATA-bridge", "ZTE-F620G"])

    def test_profile_vlan_parser_handles_supported_formats(self):
        cases = [
            ("def-vlan 1415", "1415"),
            ("service INET gemport 1 vlan 1229", "1229"),
            ("service INET gemport 1 cos 0 vlan 1234", "1234"),
            ("vlan-filter ethuni eth_0/1 pri 0 vlan 200", "200"),
            ("vlan 4095", ""),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(_extract_profile_vlan(raw), expected)

    def test_profiles_rpc_validates_olt_and_dispatches(self):
        expected = {"profiles": ["CDATA-bridge"], "source": "oxidized"}
        with patch("olt_rpc_reg._profiles_sync", return_value=expected) as run:
            self.assertEqual(asyncio.run(profiles({"olt": "OLT-A"})), expected)
            run.assert_called_once_with("OLT-A")
        for value in ("OLT-A;reboot", "OLT-A" + chr(10) + "show", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                asyncio.run(profiles({"olt": value}))

    def test_vlan_rpc_returns_empty_without_profile_and_validates_profile(self):
        self.assertEqual(asyncio.run(vlan_from_profile({
            "olt": "OLT-A", "profile": ""})), {"vlan": ""})
        with patch("olt_rpc_reg._vlan_from_profile_sync",
                   return_value={"vlan": "1415", "source": "oxidized"}) as run:
            result = asyncio.run(vlan_from_profile({
                "olt": "OLT-A", "profile": "PPPOE-bridge"}))
        self.assertEqual(result, {"vlan": "1415", "source": "oxidized"})
        run.assert_called_once_with("OLT-A", "PPPOE-bridge")
        for value in ("profile name;reboot", "bad profile"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                asyncio.run(vlan_from_profile({"olt": "OLT-A", "profile": value}))

    def test_detect_rpc_validates_and_preserves_partial_result_contract(self):
        expected = {"onu_type": "", "line_profile": "CDATA",
                    "service_profile": "", "profiles": [], "vlan": ""}
        with patch("olt_rpc_reg._detect_sync", return_value=expected) as run:
            result = asyncio.run(detect({"olt": "OLT-A", "sn": "ZTEG12345678"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "ZTEG12345678")
        with self.assertRaises(ValueError):
            asyncio.run(detect({"olt": "OLT-A", "sn": "bad;serial"}))

    def test_adapter_routes_all_three_registration_reads(self):
        from olt_rpc_adapter import OltReadOnlyRpcAdapter
        adapter = OltReadOnlyRpcAdapter.__new__(OltReadOnlyRpcAdapter)
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"profiles": []}) as call:
            adapter.reg_profiles("OLT-A")
            call.assert_called_with("reg.profiles", {"olt": "OLT-A"}, timeout=45.0)
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"vlan": ""}) as call:
            adapter.reg_vlan_from_profile("OLT-A", "PPPOE")
            call.assert_called_with("reg.vlan_from_profile",
                                    {"olt": "OLT-A", "profile": "PPPOE"},
                                    timeout=45.0)
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={}) as call:
            adapter.reg_detect("OLT-A", "ZTEG12345678")
            call.assert_called_with("reg.detect",
                                    {"olt": "OLT-A", "sn": "ZTEG12345678"},
                                    timeout=60.0)


if __name__ == "__main__":
    unittest.main()
