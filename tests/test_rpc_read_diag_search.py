"""Consolidated tests for OLT Connection Service read/diagnostics/search/port-state/Oxidized RPC paths."""
from __future__ import annotations

import tests  # noqa: F401  (hermetic SQLite/config test environment)

import unittest
from unittest.mock import Mock
from olt_rpc.adapter import OltReadOnlyRpcAdapter
import asyncio
from unittest.mock import Mock, patch, AsyncMock
from olt_connection_service import build_handlers
from olt_rpc.server import ALLOWED_METHODS
import threading
from unittest.mock import Mock, patch
from unittest.mock import patch
from olt_rpc.diagnostics import detail, _identity as _diag_identity, eth
from olt_rpc.copy_read import _validate as _validate_copy_read, read_by_sn
from olt_rpc.copy_port import validate_read_port, read_port
from olt_rpc.oxidized import _validate_locations, check_duplicates, delete_duplicates
from olt_rpc.diag_search import search_by_sn, search_by_mac
from olt_rpc.state import _olt, _indices, _identity as _state_identity, state_all, port_state_time
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from olt_rpc.copy_oxidized import _validate as _validate_copy_oxd, read_port_oxidized
import importlib.machinery
import importlib.util
import os
from flask import Flask
from olt_rpc.port_reads import _olt_ports_sync, olt_ports
from routes.api_v1 import api_v1

from pathlib import Path as _MergePath
ROOT = _MergePath(__file__).resolve().parents[1]
root = ROOT

# ══ From test_delta4d1_adapter_regression.py ═════════════════════════════════════════════

class Delta4D1AdapterRegressionTests(unittest.TestCase):
    def make_adapter(self):
        adapter = OltReadOnlyRpcAdapter.__new__(OltReadOnlyRpcAdapter)
        adapter._call = Mock(return_value={"state": "completed"})
        return adapter

    def test_registration_adapter_survives_d4d2_update(self):
        adapter = self.make_adapter()
        params = {"operation_id": "12345678abcdef00"}
        adapter.onu_register(params)
        adapter._call.assert_called_once_with("onu.register", params, timeout=150.0)

    def test_operation_status_adapter_survives_d4d2_update(self):
        adapter = self.make_adapter()
        adapter.onu_operation_status("12345678abcdef00")
        adapter._call.assert_called_once_with("onu.operation.status", {"operation_id": "12345678abcdef00"})

    def test_d4d2_detail_adapter_is_preserved(self):
        adapter = self.make_adapter()
        adapter.detail("OLT-A", "gpon-onu_1/1/1:1")
        adapter._call.assert_called_once_with("diagnostics.detail", {"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"}, timeout=60.0)



# ══ From test_stage5b_delta4b.py ═════════════════════════════════════════════

class Delta4BHandlersTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = Mock()
        self.manager.bras_status.return_value = {"BRAS-A": True}
        self.manager.init_bras.return_value = {"BRAS-A": True}
        self.manager.bras_search.return_value = ([{"user": "u1"}], [])
        self.manager.bras_cmd.return_value = "ok"
        self.manager.bras_clear_all.return_value = (2, 0)
        self.manager.monitor_snapshot.return_value = {"olts": [], "bras": []}
        self.manager.reset_olt_pool.return_value = None
        self.settings = {
            "bras": [{"name": "BRAS-A", "host": "192.0.2.20"}],
            "olts": [{"name": "OLT-A", "host": "192.0.2.10"}],
        }
        patcher = patch("db.load_settings", return_value=self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.handlers = build_handlers(self.manager)

    async def test_rpc_methods_are_allowlisted(self):
        expected = {
            "bras.status", "bras.connect", "bras.search", "bras.clear",
            "bras.clear_all", "bras.traffic", "monitor.snapshot", "monitor.reset_olt",
        }
        self.assertTrue(expected.issubset(ALLOWED_METHODS))
        self.assertTrue(expected.issubset(self.handlers))

    async def test_bras_status_and_connect(self):
        self.assertEqual(await self.handlers["bras.status"]({}), {"BRAS-A": True})
        self.assertEqual(await self.handlers["bras.connect"]({}), {"BRAS-A": True})
        self.manager.init_bras.assert_called_once_with(self.settings["bras"])

    async def test_bras_search_rejects_control_chars(self):
        with self.assertRaises(ValueError):
            await self.handlers["bras.search"]({"query": "user\nshow version"})
        self.manager.bras_search.assert_not_called()

    async def test_bras_search_accepts_username_and_mac(self):
        result = await self.handlers["bras.search"]({"query": "alice@example"})
        self.assertEqual(result["sessions"], [{"user": "u1"}])
        await self.handlers["bras.search"]({"query": "aabb.ccdd.eeff"})
        self.assertEqual(self.manager.bras_search.call_count, 2)

    async def test_bras_clear_constructs_command_server_side(self):
        result = await self.handlers["bras.clear"]({
            "bras": "BRAS-A", "interface": "ge-0/0/0"
        })
        self.assertEqual(result, {"result": "ok"})
        self.manager.bras_cmd.assert_called_once_with(
            "BRAS-A", "clear subscriber session identifier interface ge-0/0/0", 30
        )

    async def test_bras_clear_all_validates_each_target(self):
        result = await self.handlers["bras.clear_all"]({
            "sessions": [{"bras": "BRAS-A", "interface": "ge-0/0/0"}] * 2
        })
        self.assertEqual(result, {"ok": 2, "fail": 0})
        with self.assertRaises(ValueError):
            await self.handlers["bras.clear_all"]({
                "sessions": [{"bras": "NOT-CONFIGURED", "interface": "ge-0/0/0"}]
            })

    async def test_monitor_uses_service_inventory_and_reset_validates_host(self):
        await self.handlers["monitor.snapshot"]({"probe": False})
        self.manager.monitor_snapshot.assert_called_once_with(
            self.settings["olts"], self.settings["bras"], False
        )
        with self.assertRaises(ValueError):
            await self.handlers["monitor.reset_olt"]({"host": "192.0.2.99"})
        result = await self.handlers["monitor.reset_olt"]({"host": "192.0.2.10"})
        self.assertEqual(result, {"host": "192.0.2.10", "state": "accepted"})
        self.manager.reset_olt_pool.assert_called_once_with("192.0.2.10", restore=True)

    async def test_monitor_rejects_non_boolean_probe(self):
        with self.assertRaises(ValueError):
            await self.handlers["monitor.snapshot"]({"probe": "1"})



# ══ From test_stage5b_delta4c.py ═════════════════════════════════════════════

class Delta4CUncfgTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = Mock()
        self.manager.get_rogue.return_value = {"OLT-A": {
            "rogues": [{"sn": "ZTEG12345678"}], "checked_at": "2026-12-12T10:00:00Z"
        }}
        self.manager._rogue_lock = threading.Lock()
        self.manager._rogue = {"OLT-A": {
            "rogues": [{"sn": "ZTEG12345678"}, {"sn": "ZTEG87654321"}],
            "checked_at": "2026-12-12T10:00:00Z"
        }}
        self.manager._sio = Mock()
        self.settings = {"olts": [{"name": "OLT-A"}, {"name": "OLT-A-ALIAS"}], "bras": []}
        patcher = patch("db.load_settings", return_value=self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.handlers = build_handlers(self.manager)

    async def test_uncfg_methods_are_allowlisted(self):
        expected = {"uncfg.status", "uncfg.check", "uncfg.remove"}
        self.assertTrue(expected.issubset(ALLOWED_METHODS))
        self.assertTrue(expected.issubset(self.handlers))

    async def test_status_returns_service_owned_cache(self):
        self.assertEqual(await self.handlers["uncfg.status"]({}),
                         self.manager.get_rogue.return_value)

    async def test_check_builds_tasks_from_service_config_not_rpc_payload(self):
        cfg = {
            "name": "OLT-A", "host": "192.0.2.10", "community": "public",
            "vendor": "zte", "username": "u", "password": "p",
            "prompt": "#", "username_prompt": "U:", "password_prompt": "P:"
        }
        with patch("olt_driver.get_olt_config", return_value=cfg), patch(
                "olt_driver.cmd", return_value="show gpon onu uncfg"):
            result = await self.handlers["uncfg.check"]({
                "host": "198.51.100.1", "command": "evil"
            })
        self.assertEqual(result, {"ok": True, "olts": 1})
        self.manager.check_uncfg_tasks.assert_called_once()
        tasks = self.manager.check_uncfg_tasks.call_args.args[0]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["host"], "192.0.2.10")
        self.assertEqual(tasks[0]["password"], "p")
        self.assertNotIn("evil", str(tasks))

    async def test_remove_validates_serial_and_updates_cache(self):
        with self.assertRaises(ValueError):
            await self.handlers["uncfg.remove"]({"olt": "OLT-A", "sn": "bad\nserial"})
        with patch("db.db_conn") as db_conn, patch("db.execute") as execute:
            db_conn.return_value.__enter__.return_value = object()
            result = await self.handlers["uncfg.remove"]({"olt": "OLT-A", "sn": "zteg12345678"})
        self.assertTrue(result["removed"])
        self.assertEqual(self.manager._rogue["OLT-A"]["rogues"],
                         [{"sn": "ZTEG87654321"}])
        execute.assert_called_once()
        self.manager._sio.emit.assert_called_once()



# ══ From test_stage5b_delta4d1.py ═════════════════════════════════════════════

class Delta4D1AdapterTests(unittest.TestCase):
    def make_adapter(self):
        adapter = OltReadOnlyRpcAdapter.__new__(OltReadOnlyRpcAdapter)
        adapter._call = Mock(return_value={"state": "completed"})
        return adapter

    def test_registration_uses_typed_rpc_method(self):
        adapter = self.make_adapter()
        params = {
            "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
            "sn": "ZTEG12345678", "user": "operator",
            "operation_id": "12345678abcdef00",
        }
        result = adapter.onu_register(params)
        self.assertEqual(result["state"], "completed")
        adapter._call.assert_called_once_with("onu.register", params, timeout=150.0)

    def test_operation_status_uses_only_operation_id(self):
        adapter = self.make_adapter()
        adapter.onu_operation_status("12345678abcdef00")
        adapter._call.assert_called_once_with(
            "onu.operation.status", {"operation_id": "12345678abcdef00"}
        )



# ══ From test_stage5b_delta4d2.py ═════════════════════════════════════════════

class Stage5BDelta4D2Tests(unittest.TestCase):
    def test_detail_rejects_noncanonical_onu(self):
        with self.assertRaises(ValueError):
            _diag_identity({"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1;show version"})

    def test_detail_dispatches_only_validated_identity(self):
        async def run():
            with patch("olt_rpc.diagnostics._detail_sync", return_value={
                "olt": "OLT-A", "onu": "gpon-onu_1/1/1:1", "info": {},
                "history": [], "last_offline_at": None, "signals": {}, "macs": [],
            }) as sync:
                result = await detail({"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"})
                self.assertEqual(result["olt"], "OLT-A")
                sync.assert_called_once_with("OLT-A", "gpon-onu_1/1/1:1")
        asyncio.run(run())

    def test_detail_rejects_control_chars_in_olt_name(self):
        with self.assertRaises(ValueError):
            _diag_identity({"olt": "OLT-A\n", "onu": "gpon-onu_1/1/1:1"})



# ══ From test_stage5b_delta4d4a.py ═════════════════════════════════════════════

class Delta4D4ATests(unittest.TestCase):
    def test_validation_normalizes_serial_numbers(self):
        olt, sns, force_iface = _validate_copy_read({
            "olt": "OLT-A", "sns": ["zteg1234"], "force_iface": ""
        })
        self.assertEqual(olt, "OLT-A")
        self.assertEqual(sns, ["ZTEG1234"])
        self.assertEqual(force_iface, "")

    def test_validation_rejects_cli_injection_and_invalid_interface(self):
        with self.assertRaises(ValueError):
            _validate_copy_read({"olt": "OLT-A", "sns": ["SN1; reboot"]})
        with self.assertRaises(ValueError):
            _validate_copy_read({"olt": "OLT-A", "sns": ["ZTEG1234"],
                       "force_iface": "gpon-onu_1/1/1:1\nshow run"})

    def test_read_by_sn_runs_in_worker_and_preserves_response_shape(self):
        expected = {"onus": [{"sn": "ZTEG1234"}], "errors": [], "conflicts": []}
        with patch("olt_rpc.copy_read._read_by_sn_sync", return_value=expected) as run:
            result = asyncio.run(read_by_sn({
                "olt": "OLT-A", "sns": ["ZTEG1234"], "force_iface": ""
            }))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", ["ZTEG1234"], "")



# ══ From test_stage5b_delta4d4b.py ═════════════════════════════════════════════

class Delta4D4BTests(unittest.TestCase):
    def test_validate_port_request(self):
        self.assertEqual(
            validate_read_port({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                "phase_filter": "not_working", "user": "operator",
                "task_id": "1234abcd",
            }),
            ("OLT-A", "gpon-olt_1/1/1", "not_working", "operator", "1234abcd"),
        )

    def test_rejects_cli_injection_and_invalid_filters(self):
        for params in (
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1; reboot"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1", "phase_filter": "all; show"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1", "user": "operator\\n"},
        ):
            with self.assertRaises(ValueError):
                validate_read_port(params)

    def test_handler_runs_device_read_in_worker_thread(self):
        expected = {"task_id": "1234abcd", "onus": [], "errors": []}
        with patch("olt_rpc.copy_port._read_port_sync", return_value=expected) as run:
            result = asyncio.run(read_port({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                "phase_filter": "all", "user": "operator", "task_id": "1234abcd",
            }))
        self.assertEqual(result, expected)
        run.assert_called_once()



# ══ From test_stage5b_delta4d4c.py ═════════════════════════════════════════════

class Delta4D4CTests(unittest.TestCase):
    def test_validate_normalizes_and_deduplicates_locations(self):
        rows = _validate_locations([
            {"olt_name": "OLT-A", "onu_iface": "GPON-ONU_1/1/1:7", "sn": "zteg1234"},
            {"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:7", "sn": "ZTEG1234"},
        ])
        self.assertEqual(rows, [{
            "olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:7", "sn": "ZTEG1234"
        }])

    def test_rejects_cli_injection_and_invalid_interfaces(self):
        invalid = [
            [{"olt_name": "OLT-A; reboot", "onu_iface": "gpon-onu_1/1/1:1"}],
            [{"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:1; reboot"}],
            [{"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:1\\nshow run"}],
            [{"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:1", "sn": "bad\\nvalue"}],
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                _validate_locations(value)

    def test_limits_batch_size(self):
        with self.assertRaises(ValueError):
            _validate_locations([])
        # Must support real deployments with >512 duplicate locations (e.g. 676+), sn=None, and xgpon
        large = [
            {"olt_name": f"OLT-{i // 128}", "onu_iface": f"gpon-onu_1/1/{(i % 128) // 32 + 1}:{(i % 32) + 1}",
             "sn": None if i == 0 else f"ZTEG{i:08X}"}
            for i in range(680)
        ]
        large.append({"olt_name": "OLT-XG", "onu_iface": "xgpon-onu_1/2/3:4", "sn": "ZTEG9999"})
        validated = _validate_locations(large)
        self.assertEqual(len(validated), 681)
        self.assertEqual(validated[0]["sn"], "")
        self.assertEqual(validated[-1]["onu_iface"], "xgpon-onu_1/2/3:4")

    def test_duplicates_check_route_chunks_large_rpc_batches(self):
        from routes.oxidized import oxidized_bp
        app = Flask(__name__)
        app.secret_key = "test-oxd-dups"
        app.register_blueprint(oxidized_bp)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user"] = "adm"
            sess["role"] = "admin"
        locations = [
            {"olt_name": f"OLT-{i % 4}", "onu_iface": f"gpon-onu_1/1/{(i // 64) + 1}:{(i % 64) + 1}", "sn": f"ZTEG{i:04X}"}
            for i in range(676)
        ]
        batches = []

        def fake_check(_self, batch):
            batches.append(len(batch))
            return {"results": [{"olt_name": x["olt_name"], "onu_iface": x["onu_iface"],
                                 "status": "working", "last_change": ""} for x in batch]}

        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service",
            "OLT_RPC_TOKEN": "t" * 40,
        }, clear=False), \
             patch("auth.refresh_session", return_value={"role": "admin"}), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.oxidized_duplicates_check", fake_check):
            resp = client.post("/api/oxidized/duplicates/check", json={"locations": locations})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json["results"]), 676)
        self.assertEqual(batches, [500, 176])

    def test_check_dispatches_validated_locations_to_worker(self):
        expected = {"results": []}
        with patch("olt_rpc.oxidized._check_sync", return_value=expected) as run:
            result = asyncio.run(check_duplicates({
                "locations": [{"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:1"}]
            }))
        self.assertEqual(result, expected)
        run.assert_called_once()

    def test_delete_dispatches_validated_items_to_worker(self):
        expected = {"results": [], "ok": 0, "failed": 0}
        with patch("olt_rpc.oxidized._delete_sync", return_value=expected) as run:
            result = asyncio.run(delete_duplicates({
                "items": [{"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:1"}]
            }))
        self.assertEqual(result, expected)
        run.assert_called_once()



# ══ From test_stage5b_delta4d4d.py ═════════════════════════════════════════════

class Delta4D4DTests(unittest.TestCase):
    def test_identity_rejects_noncanonical_onu(self):
        for onu in ("gpon-onu_1/1/1:1;reboot", "gpon-onu_1/1/1:1\\nshow run",
                    "gpon-olt_1/1/1"):
            with self.subTest(onu=onu), self.assertRaises(ValueError):
                _diag_identity({"olt": "OLT-A", "onu": onu})

    def test_eth_dispatches_only_validated_identity(self):
        expected = {"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1",
                    "eth_ifaces": [], "raw": ""}
        with patch("olt_rpc.diagnostics._eth_sync", return_value=expected) as run:
            result = asyncio.run(eth({"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "gpon-onu_1/1/1:1")

    def test_adapter_uses_typed_eth_rpc_method(self):
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"eth_ifaces": []}) as call:
            adapter = OltReadOnlyRpcAdapter(token="x" * 32)
            result = adapter.eth("OLT-A", "gpon-onu_1/1/1:1")
        self.assertEqual(result, {"eth_ifaces": []})
        call.assert_called_once_with("diagnostics.eth",
                                     {"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"},
                                     timeout=30.0)



# ══ From test_stage5b_delta4d4e.py ═════════════════════════════════════════════

class Delta4D4ETests(unittest.TestCase):
    def test_search_by_sn_rejects_command_injection(self):
        with self.assertRaises(ValueError):
            asyncio.run(search_by_sn({"olt": "OLT-A", "sn": "ABC; reboot"}))

    def test_search_by_sn_dispatches_validated_parameters(self):
        expected = {"found": ["gpon-onu_1/1/1:3"], "raw": "gpon-onu_1/1/1:3"}
        with patch("olt_rpc.diag_search._search_by_sn_sync", return_value=expected) as run:
            result = asyncio.run(search_by_sn({"olt": "OLT-A", "sn": "ZTEG12345678"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "ZTEG12345678")

    def test_search_by_mac_rejects_invalid_mac(self):
        with self.assertRaises(ValueError):
            asyncio.run(search_by_mac({"olt": "OLT-A", "mac": "aa:bb:cc;reboot"}))

    def test_search_by_mac_normalizes_and_dispatches(self):
        expected = {"found": [], "rows": [], "mac": "aabb.ccdd.eeff"}
        with patch("olt_rpc.diag_search._search_by_mac_sync", return_value=expected) as run:
            result = asyncio.run(search_by_mac({"olt": "OLT-A", "mac": "AA:BB:CC:DD:EE:FF"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "aabbccddeeff")

    def test_adapter_uses_typed_search_methods(self):
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        with patch.object(OltReadOnlyRpcAdapter, "_call", side_effect=[{"found": []}, {"rows": []}]) as call:
            adapter = OltReadOnlyRpcAdapter(token="x" * 32)
            adapter.search_by_sn("OLT-A", "ZTEG12345678")
            adapter.search_by_mac("OLT-A", "aabbccddeeff")
        self.assertEqual(call.call_args_list[0].args[:2],
                         ("diagnostics.search_by_sn", {"olt": "OLT-A", "sn": "ZTEG12345678"}))
        self.assertEqual(call.call_args_list[1].args[:2],
                         ("diagnostics.search_by_mac", {"olt": "OLT-A", "mac": "aabbccddeeff"}))



# ══ From test_stage5b_delta4d4f.py ═════════════════════════════════════════════

class Delta4D4FTests(unittest.TestCase):
    def test_olt_name_rejects_control_and_cli_delimiters(self):
        for value in ("OLT-A; reboot", "OLT-A|show run", "OLT-A" + chr(10) + "show run", "   "):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _olt(value)

    def test_indices_are_bounded_and_canonical(self):
        self.assertEqual(_indices(["1/1/1:1", "1/1/1:2"]),
                         ["1/1/1:1", "1/1/1:2"])
        for value in (["1/1/1:1; reboot"], ["1/1/1:1" + chr(10) + "show"], ["1/1/1:1"] * 513):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _indices(value)

    def test_identity_accepts_only_canonical_gpon_onu(self):
        self.assertEqual(_state_identity({"olt": "OLT-A", "onu": "gpon-onu_1/1/1:7"}),
                         ("OLT-A", "gpon-onu_1/1/1:7"))
        with self.assertRaises(ValueError):
            _state_identity({"olt": "OLT-A", "onu": "gpon-onu_1/1/1:7;reboot"})

    def test_state_all_dispatches_validated_olt_to_worker(self):
        expected = {"states": [{"idx": "1/1/1:1"}]}
        with patch("olt_rpc.state._state_all_sync", return_value=expected) as run:
            result = asyncio.run(state_all({"olt": "OLT-A"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A")

    def test_port_state_time_dispatches_typed_fields(self):
        expected = {"times": {}, "source": "snmp"}
        with patch("olt_rpc.state._port_state_time_sync", return_value=expected) as run:
            result = asyncio.run(port_state_time({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                "idx_list": ["1/1/1:1"],
            }))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "gpon-olt_1/1/1", ["1/1/1:1"])


    def test_adapter_uses_typed_state_rpc_methods(self):
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        adapter = OltReadOnlyRpcAdapter.__new__(OltReadOnlyRpcAdapter)
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"states": []}) as call:
            self.assertEqual(adapter.state_all("OLT-A"), {"states": []})
            call.assert_called_with("diagnostics.state_all", {"olt": "OLT-A"}, timeout=90.0)
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"raw": ""}) as call:
            self.assertEqual(adapter.onu_interface("OLT-A", "gpon-onu_1/1/1:1"), {"raw": ""})
            call.assert_called_with("diagnostics.onu_interface",
                                    {"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"},
                                    timeout=30.0)

    def test_rejects_noncanonical_port(self):
        with self.assertRaises(ValueError):
            asyncio.run(port_state_time({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1; reboot",
                "idx_list": [],
            }))



# ══ From test_stage5b_delta4d5c_c.py ═════════════════════════════════════════════

class Delta4D5CCopyOxidizedTests(unittest.TestCase):
    def test_validate_accepts_canonical_read_request(self):
        self.assertEqual(_validate_copy_oxd({
            "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
            "phase_filter": "not_working",
        }), ("OLT-A", "gpon-olt_1/1/1", "not_working"))

    def test_validate_rejects_command_injection_and_invalid_filter(self):
        bad = [
            {"olt": "OLT-A; reboot", "olt_port": "gpon-olt_1/1/1"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1; reboot"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1", "phase_filter": "working"},
            {"olt": "OLT-A" + chr(10) + "show", "olt_port": "gpon-olt_1/1/1"},
        ]
        for params in bad:
            with self.subTest(params=params), self.assertRaises(ValueError):
                _validate_copy_oxd(params)

    def test_rpc_dispatches_only_validated_business_parameters(self):
        expected = {"onus": [], "errors": [], "source": "oxidized"}
        with patch("olt_rpc.copy_oxidized._read_port_oxidized_sync",
                   return_value=expected) as run:
            result = asyncio.run(read_port_oxidized({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                "phase_filter": "all",
            }))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "gpon-olt_1/1/1", "all")

    def test_rpc_method_is_allowlisted(self):
        self.assertIn("onu.copy.read_port_oxidized", ALLOWED_METHODS)


    def test_service_registers_rpc_handler_and_every_handler_is_allowlisted(self):
        async def run():
            expected = {"onus": [], "errors": [], "source": "oxidized"}
            with patch("olt_rpc.copy_oxidized.read_port_oxidized",
                       new=AsyncMock(return_value=expected)):
                handlers = build_handlers(SimpleNamespace())
                self.assertIn("onu.copy.read_port_oxidized", handlers)
                self.assertTrue(set(handlers).issubset(ALLOWED_METHODS))
                result = await handlers["onu.copy.read_port_oxidized"]({
                    "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                    "phase_filter": "all",
                })
                self.assertEqual(result, expected)
        asyncio.run(run())

    def test_adapter_uses_typed_rpc_method(self):
        with patch.object(OltReadOnlyRpcAdapter, "_call",
                          return_value={"onus": [], "errors": [], "source": "oxidized"}) as call:
            adapter = OltReadOnlyRpcAdapter(token="x" * 32)
            adapter.onu_read_port_oxidized("OLT-A", "gpon-olt_1/1/1", "not_working")
        call.assert_called_once_with(
            "onu.copy.read_port_oxidized",
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
             "phase_filter": "not_working"},
            timeout=150.0,
        )



# ══ From test_stage5b_delta4d5d_d2.py ═════════════════════════════════════════════

class Delta4D5DD2ServiceTests(unittest.TestCase):
    def test_olt_ports_requires_valid_name(self):
        async def run():
            for value in ("", "OLT-A;write", None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    await olt_ports({"olt": value})
        asyncio.run(run())

    def test_olt_ports_runs_snmp_inside_service(self):
        with patch("olt_driver.get_olt_config", return_value={
            "host": "192.0.2.1", "community": "public"
        }), patch("snmp.get_gpon_ports_sync",
                  return_value=["gpon-olt_1/1/1", "gpon-olt_1/1/2"]) as snmp:
            result = _olt_ports_sync("OLT-A")
        self.assertEqual(result["source"], "snmp")
        self.assertEqual(len(result["ports"]), 2)
        snmp.assert_called_once_with("192.0.2.1", "public")

    def test_olt_ports_rejects_missing_community(self):
        with patch("olt_driver.get_olt_config", return_value={
            "host": "192.0.2.1", "community": ""
        }), patch("snmp.get_gpon_ports_sync",
                  side_effect=AssertionError("SNMP must not run without community")):
            with self.assertRaisesRegex(ValueError, "community"):
                _olt_ports_sync("OLT-A")

    def test_handler_is_registered_and_allowlisted(self):
        handlers = build_handlers(object())
        self.assertIn("diagnostics.olt_ports", handlers)
        self.assertIn("diagnostics.olt_ports", ALLOWED_METHODS)


class Delta4D5DD2ApiRoutesTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {"X-API-Key": "test"}
        self.enterContext(patch(
            "routes.api_v1._resolve_api_key",
            return_value={"role": "user", "name": "test-key"}))

    def test_port_signals_routes_through_typed_rpc(self):
        entries = [{"onu_iface": "gpon-onu_1/2/3:1", "onu_rx": "-20"}]
        with patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.port_signals",
                   return_value={"entries": entries, "source": "snmp"}) as rpc, \
             patch("olt_driver.get_olt_config",
                   side_effect=AssertionError("Flask must not resolve OLT config") ):
            response = self.client.get(
                "/api/v1/port/OLT-A/signals?port=gpon-olt_1/2/3",
                headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.json["data"]["entries"], entries)
        rpc.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")

    def test_port_state_uses_port_specific_rpc_not_olt_wide_state(self):
        states = [{"idx": "1/2/3:1", "phase": "working"},
                  {"idx": "1/2/3:2", "phase": "LOS"}]
        with patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.port_state",
                   return_value={"states": states, "source": "snmp"}) as port_rpc, \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.state_all",
                   side_effect=AssertionError("must request only selected port")):
            response = self.client.get(
                "/api/v1/port/OLT-A/state?port=gpon-olt_1/2/3&phase=working",
                headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.json["data"]["port"], "gpon-olt_1/2/3")
        self.assertEqual(response.json["data"]["count"], 1)
        self.assertEqual(len(response.json["data"]["states"]), 1)
        port_rpc.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")

    def test_olt_ports_routes_through_typed_rpc(self):
        ports = ["gpon-olt_1/1/1", "gpon-olt_1/1/2"]
        with patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.olt_ports",
                   return_value={"ports": ports, "source": "snmp"}) as rpc, \
             patch("olt_driver.get_olt_config",
                   side_effect=AssertionError("Flask must not resolve OLT config") ):
            response = self.client.get("/api/v1/olt/OLT-A/ports", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.json["data"]["ports"], ports)
        rpc.assert_called_once_with("OLT-A")

    def test_port_signals_keeps_direct_path_when_routing_disabled(self):
        entries = [{"onu_iface": "gpon-onu_1/2/3:1"}]
        with patch.dict(os.environ, {"OLT_RPC_ROUTING": "0"}), \
             patch("olt_driver.get_olt_config", return_value={
                 "host": "192.0.2.1", "community": "public"
             }), patch("snmp.snmp_port_signals_sync", return_value=entries):
            response = self.client.get(
                "/api/v1/port/OLT-A/signals?port=gpon-olt_1/2/3",
                headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.json["data"]["entries"], entries)



if __name__ == '__main__':
    unittest.main()
