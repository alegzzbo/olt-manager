import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from olt_rpc_incidents import (
    _ports, _summarize, _since, olt_enrichment, port_offline_summary,
)
from olt_connection_service import build_handlers
from olt_rpc_server import ALLOWED_METHODS


class Delta4D5DD3CValidationTests(unittest.TestCase):
    def test_rejects_untrusted_olt_port_and_time_window(self):
        async def run():
            with self.assertRaises(ValueError):
                await olt_enrichment({"olt": "OLT-A", "ports": ["gpon-olt_1/2/3;write"]})
            with self.assertRaises(ValueError):
                await olt_enrichment({"olt": "OLT-A", "window_min": 0})
            with self.assertRaises(ValueError):
                await port_offline_summary({"olt": "OLT-A", "olt_port": "../../x"})
        asyncio.run(run())

    def test_more_than_eight_affected_ports_preserves_olt_wide_query_contract(self):
        ports = [f"gpon-olt_1/1/{i}" for i in range(1, 10)]
        self.assertEqual(_ports(ports), [])

    def test_summary_filters_by_timestamp_and_computes_mass_cause(self):
        result = _summarize({
            1: {"time": "2026-12-12 10:00:00", "cause": "DyingGasp"},
            2: {"time": "2026-12-12 10:01:00", "cause": "DyingGasp"},
            3: {"time": "2026-12-12 09:00:00", "cause": "LOS"},
        }, "2026-12-12 09:30:00", 2, .6)
        self.assertEqual(result, {
            "total": 2, "causes": {"DyingGasp": 2}, "mass": "DyingGasp", "ratio": 1.0,
        })

    def test_started_at_validation(self):
        with self.assertRaises(ValueError):
            _since(15, "not-a-date")


class Delta4D5DD3CServiceTests(unittest.TestCase):
    def test_handlers_are_registered_and_allowlisted(self):
        handlers = build_handlers(types.SimpleNamespace())
        for method in ("incidents.olt_enrichment", "incidents.port_offline_summary"):
            self.assertIn(method, handlers)
            self.assertIn(method, ALLOWED_METHODS)

    def test_olt_enrichment_resolves_credentials_inside_service_and_returns_summary(self):
        fake_driver = types.ModuleType("olt_driver")
        fake_driver.get_olt_config = lambda name: {
            "host": "192.0.2.10", "community": "private", "vendor": "zte"
        }
        fake_snmp = types.ModuleType("snmp")
        fake_snmp.get_port_offline_info_snmp_sync = lambda *a: {
            1: {"time": "2026-12-12 10:00:00", "cause": "LOS"},
            2: {"time": "2026-12-12 10:01:00", "cause": "LOS"},
        }
        fake_snmp.get_olt_offline_info_snmp_sync = lambda *a: {}
        fake_db = types.ModuleType("db")
        fake_db.load_settings = lambda: {"incidents": {"mass_min": 2, "mass_ratio": .6}}
        with patch.dict(sys.modules, {
            "olt_driver": fake_driver, "snmp": fake_snmp, "db": fake_db,
        }), patch("olt_rpc_incidents._host_alive", return_value=True):
            from olt_rpc_incidents import _enrich_sync
            result = _enrich_sync("OLT-A", ["gpon-olt_1/2/3"], 15,
                                  "2026-12-12 10:10:00", 2.0)
        self.assertEqual(result["reach"], "up")
        self.assertEqual(result["snmp"]["mass"], "LOS")
        self.assertEqual(result["snmp"]["total"], 2)

    def test_port_summary_returns_none_when_olt_is_unconfigured(self):
        fake_driver = types.ModuleType("olt_driver")
        fake_driver.get_olt_config = lambda name: (_ for _ in ()).throw(ValueError("missing"))
        with patch.dict(sys.modules, {"olt_driver": fake_driver}):
            result = asyncio.run(port_offline_summary({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3"
            }))
        self.assertIsNone(result["summary"])
        self.assertEqual(result["reach"], "unknown_olt")


if __name__ == "__main__":
    unittest.main()
