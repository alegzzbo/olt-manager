"""Consolidated tests for ONU copy/migration, registration, port actions, flap, API v1, incidents, and settings RPC paths."""
from __future__ import annotations

import tests  # noqa: F401  (hermetic SQLite/config test environment)

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch
from olt_rpc.migration import MigrationJobManager, OperationConflict as _MigrationOperationConflict
from unittest.mock import Mock
from olt_service.redis_events import RedisStreamEventRelay
from olt_rpc.migration import _MIGRATION_PROGRESS, _report_progress
from unittest.mock import patch
from olt_rpc.reg import _olt, _port, _sn, free_lead, check_replace
from olt_rpc.reg import (
    _parse_remote_profiles, _extract_profile_vlan, profiles,
    vlan_from_profile, detect,
)
from pathlib import Path
from olt_rpc.copy_oxidized import _validate as _validate_copy_oxd, discover_port
import os
import re
from flask import Flask
from routes.copy_onu import copy_bp
import importlib.machinery
import importlib.util
import sys
from routes.api_v1 import api_v1
from types import SimpleNamespace
from olt_rpc.operations import OperationLedger, OperationConflict
from olt_rpc.actions import _validate_action, execute_action
from olt_connection_service import build_handlers
from olt_rpc.server import ALLOWED_METHODS
from unittest.mock import patch, call
from olt_rpc.actions import _validate_flap, _run_flap_sync, onu_flap
from olt_rpc.operations import OperationLedger
from routes.diag import diag_bp
from olt_rpc.operations import OperationLedger, delete_onu
import types
from unittest.mock import patch, AsyncMock
from olt_rpc.port_reads import _validate as _validate_port_reads, port_state, port_signals
from olt_rpc.reg import unconfigured
from routes.reg import reg_bp
from unittest.mock import Mock, patch
from routes.settings import settings_bp
from olt_rpc.incidents import (
    _ports, _summarize, _since, olt_enrichment, onus_working, port_offline_summary,
)

from pathlib import Path as _MergePath
ROOT = _MergePath(__file__).resolve().parents[1]
root = ROOT

# ══ From test_stage5b_delta4d3a.py ═════════════════════════════════════════════

class Delta4D3AJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ledger = Mock()
        self.ledger._journal = None
        self.ledger.status = AsyncMock(return_value={
            "operation_id": "12345678abcdef00", "state": "completed"
        })
        self.jobs = MigrationJobManager(self.ledger)
        self.params = {"operation_id": "12345678abcdef00"}

    async def test_start_returns_without_waiting_for_migration(self):
        gate = asyncio.Event()
        async def fake_migrate(params, ledger):
            await gate.wait()
            return {"state": "completed"}
        with patch("olt_rpc.migration.validate_migration_params",
                   return_value=({"olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
                                 "onus": [], "vlan_rules": []},
                                 "12345678abcdef00", "operator", [])), \
             patch("olt_rpc.migration.migrate_onus", side_effect=fake_migrate):
            result = await self.jobs.start(self.params)
            self.assertEqual(result["state"], "queued")
            self.assertEqual(result["task_id"], self.params["operation_id"])
            status = await self.jobs.status(self.params["operation_id"])
            self.assertEqual(status["state"], "running")
            gate.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    async def test_duplicate_start_is_idempotent(self):
        gate = asyncio.Event()
        async def fake_migrate(params, ledger):
            await gate.wait()
            return {"state": "completed"}
        with patch("olt_rpc.migration.validate_migration_params",
                   return_value=({"olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
                                 "onus": [], "vlan_rules": []},
                                 "12345678abcdef00", "operator", [])), \
             patch("olt_rpc.migration.migrate_onus", side_effect=fake_migrate):
            first = await self.jobs.start(self.params)
            second = await self.jobs.start(self.params)
            self.assertFalse(first["deduplicated"])
            self.assertTrue(second["deduplicated"])
            gate.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    async def test_operation_id_cannot_be_reused_with_different_payload(self):
        with patch("olt_rpc.migration.validate_migration_params",
                   side_effect=[
                       ({"olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
                         "onus": [], "vlan_rules": []}, "12345678abcdef00", "operator", []),
                       ({"olt": "OLT-B", "target_port": "gpon-olt_1/1/1",
                         "onus": [], "vlan_rules": []}, "12345678abcdef00", "operator", []),
                   ]), patch("olt_rpc.migration.migrate_onus", new=AsyncMock()):
            await self.jobs.start(self.params)
            with self.assertRaises(_MigrationOperationConflict):
                await self.jobs.start(self.params)



# ══ From test_stage5b_delta4d3b.py ═════════════════════════════════════════════

class _FakeRedis:
    def __init__(self):
        self.rows = []

    def xadd(self, stream, fields, **kwargs):
        event_id = f"{len(self.rows) + 1}-0"
        self.rows.append((event_id, dict(fields)))
        return event_id

    def xread(self, streams, count=100, block=None):
        stream, cursor = next(iter(streams.items()))
        def key(value):
            a, b = value.split("-", 1)
            return int(a), int(b)
        rows = [(event_id, fields) for event_id, fields in self.rows
                if key(event_id) > key(cursor)]
        return [(stream, rows[:count])] if rows else []


class Delta4D3BTests(unittest.TestCase):
    def test_redis_event_relay_publishes_and_polls_room_routed_event(self):
        redis = _FakeRedis()
        relay = RedisStreamEventRelay(redis_client=redis)
        relay.emit("copy_progress", {"task_id": "abc", "msg": "registering"},
                   to="user:operator")
        result = relay.poll(cursor="0-0", limit=10)
        self.assertEqual(result["next_cursor"], "1-0")
        self.assertEqual(result["events"][0]["event"], "copy_progress")
        self.assertEqual(result["events"][0]["room"], "user:operator")
        self.assertEqual(result["events"][0]["data"]["task_id"], "abc")

    def test_progress_callback_is_context_local_and_receives_stage(self):
        seen = []
        async def callback(progress):
            seen.append(progress)
        token = _MIGRATION_PROGRESS.set(callback)
        try:
            asyncio.run(_report_progress("register", "Registering ONU", current=0, total=2))
        finally:
            _MIGRATION_PROGRESS.reset(token)
        self.assertEqual(seen[0]["stage"], "register")
        self.assertEqual(seen[0]["total"], 2)



# ══ From test_stage5b_delta4d5a.py ═════════════════════════════════════════════

class Delta4D5ATests(unittest.TestCase):
    def test_olt_name_rejects_control_and_command_delimiters(self):
        for value in ("OLT-A; reboot", "OLT-A|show run", "OLT-A" + chr(10) + "show", " "):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _olt(value)

    def test_port_and_serial_are_canonical(self):
        self.assertEqual(_port("gpon-olt_1/1/1"), "gpon-olt_1/1/1")
        self.assertEqual(_sn("ZTEG12345678"), "ZTEG12345678")
        for value in ("gpon-olt_1/1/1;reboot", "gpon-olt_1/1/1" + chr(10) + "show"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _port(value)
        with self.assertRaises(ValueError):
            _sn("ZTEG12345678;reboot")

    def test_free_lead_dispatches_only_validated_inputs(self):
        expected = {"lead": 7, "source": "snmp"}
        with patch("olt_rpc.reg._free_lead_sync", return_value=expected) as run:
            result = asyncio.run(free_lead({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "gpon-olt_1/1/1")

    def test_check_replace_rejects_invalid_vlan_and_port(self):
        base = {"olt": "OLT-A", "replace_sn": "ZTEG12345678"}
        for extra in ({"target_vlan": "4095"}, {"selected_port": "gpon-olt_1/1/1;reboot"}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                asyncio.run(check_replace({**base, **extra}))

    def test_check_replace_dispatches_validated_payload(self):
        expected = {"found": [], "config_vlans": [], "vlan_match": True}
        params = {"olt": "OLT-A", "replace_sn": "ZTEG12345678",
                  "target_vlan": "100", "selected_port": "gpon-olt_1/1/1"}
        with patch("olt_rpc.reg._check_replace_sync", return_value=expected) as run:
            result = asyncio.run(check_replace(params))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "ZTEG12345678", "100",
                                    "gpon-olt_1/1/1")

    def test_adapter_uses_typed_registration_read_methods(self):
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        adapter = OltReadOnlyRpcAdapter.__new__(OltReadOnlyRpcAdapter)
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"lead": 1}) as call:
            self.assertEqual(adapter.reg_free_lead("OLT-A", "gpon-olt_1/1/1"),
                             {"lead": 1})
            call.assert_called_with("reg.free_lead",
                                    {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1"},
                                    timeout=30.0)
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"found": []}) as call:
            self.assertEqual(adapter.reg_check_replace(
                "OLT-A", "ZTEG12345678", "100", "gpon-olt_1/1/1"), {"found": []})
            call.assert_called_with("reg.check_replace", {
                "olt": "OLT-A", "replace_sn": "ZTEG12345678",
                "target_vlan": "100", "selected_port": "gpon-olt_1/1/1",
            }, timeout=60.0)



# ══ From test_stage5b_delta4d5b.py ═════════════════════════════════════════════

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
        with patch("olt_rpc.reg._profiles_sync", return_value=expected) as run:
            self.assertEqual(asyncio.run(profiles({"olt": "OLT-A"})), expected)
            run.assert_called_once_with("OLT-A")
        for value in ("OLT-A;reboot", "OLT-A" + chr(10) + "show", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                asyncio.run(profiles({"olt": value}))

    def test_vlan_rpc_returns_empty_without_profile_and_validates_profile(self):
        self.assertEqual(asyncio.run(vlan_from_profile({
            "olt": "OLT-A", "profile": ""})), {"vlan": ""})
        with patch("olt_rpc.reg._vlan_from_profile_sync",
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
        with patch("olt_rpc.reg._detect_sync", return_value=expected) as run:
            result = asyncio.run(detect({"olt": "OLT-A", "sn": "ZTEG12345678"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "ZTEG12345678")
        with self.assertRaises(ValueError):
            asyncio.run(detect({"olt": "OLT-A", "sn": "bad;serial"}))

    def test_adapter_routes_all_three_registration_reads(self):
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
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



# ══ From test_stage5b_delta4d5c.py ═════════════════════════════════════════════

class Delta4D5CTests(unittest.TestCase):
    def test_validate_accepts_canonical_request(self):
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

    def test_discovery_dispatches_only_validated_typed_values(self):
        expected = {
            "sn_map": {"1": {"type": "F620", "sn": "ZTEG12345678"}},
            "profile_map": {"1": "CDATA"},
            "allowed_ids": ["1"],
            "vendor": "zte",
        }
        with patch("olt_rpc.copy_oxidized._discover_port_sync",
                   return_value=expected) as run:
            result = asyncio.run(discover_port({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                "phase_filter": "all",
            }))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "gpon-olt_1/1/1", "all")
        self.assertNotIn("raw", result)
        self.assertNotIn("commands", result)

    def test_adapter_uses_typed_rpc_method(self):
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        adapter = OltReadOnlyRpcAdapter.__new__(OltReadOnlyRpcAdapter)
        with patch.object(OltReadOnlyRpcAdapter, "_call",
                          return_value={"sn_map": {}, "profile_map": {},
                                        "allowed_ids": []}) as call:
            adapter.onu_copy_discover_oxidized_port(
                "OLT-A", "gpon-olt_1/1/1", "not_working")
        call.assert_called_once_with("onu.copy.discover_oxidized_port", {
            "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
            "phase_filter": "not_working",
        }, timeout=90.0)

    def test_service_registers_handler(self):
        source = Path("olt_connection_service.py").read_text(encoding="utf-8")
        self.assertIn("from olt_rpc.copy_oxidized import discover_port as onu_copy_discover_oxidized_port", source)
        self.assertIn('"onu.copy.discover_oxidized_port": onu_copy_discover_oxidized_port', source)



# ══ From test_stage5b_delta4d5c_b.py ═════════════════════════════════════════════

def _client():
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test")
    app.register_blueprint(copy_bp)
    client = app.test_client()
    with client.session_transaction() as session:
        session["user"] = "operator1"
    return client


class Delta4D5CWriteRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = _client()
        self.payload = {
            "olt": "OLT-A",
            "target_port": "gpon-olt_1/1/1",
            "onus": [{
                "sn": "ZTEGC1234567",
                "type": "F660",
                "profile": "line simple",
                "interface_lines": ["description customer"],
                "pon_mng_lines": ["service INET gemport 1 vlan 100"],
            }],
            "operator": "migration",
            "notes": "ticket-123",
            "vlan_rules": [{"from_vlan": "100", "to_vlan": "200"}],
            "operation_id": "copy-op-12345678",
        }

    def test_feature_flag_submits_typed_job_and_never_touches_olt_in_flask(self):
        expected = {"task_id": "copy-op-12345678", "operation_id": "copy-op-12345678",
                    "state": "queued", "deduplicated": False}
        with patch.dict(os.environ, {"OLT_RPC_COPY_WRITE": "1", "OLT_RPC_TOKEN": "x" * 32}), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_migrate_start",
                   return_value=expected) as rpc, \
             patch("routes.copy_onu.get_olt_config",
                   side_effect=AssertionError("Flask must not resolve OLT credentials")), \
             patch("routes.copy_onu.olt_run_write",
                   side_effect=AssertionError("Flask must not write to OLT")):
            response = self.client.post("/api/copy/write", json=self.payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["task_id"], "copy-op-12345678")
        self.assertEqual(response.json["count"], 1)
        params = rpc.call_args.args[0]
        self.assertEqual(params["olt"], "OLT-A")
        self.assertEqual(params["target_port"], "gpon-olt_1/1/1")
        self.assertEqual(params["user"], "operator1")
        self.assertEqual(params["operation_id"], "copy-op-12345678")
        self.assertEqual(params["onus"][0]["sn"], "ZTEGC1234567")
        self.assertNotIn("commands", params)

    def test_cli_injection_is_rejected_before_rpc(self):
        bad = {**self.payload, "onus": [{
            **self.payload["onus"][0],
            "interface_lines": ["description safe", "reload"],
        }]}
        with patch.dict(os.environ, {"OLT_RPC_COPY_WRITE": "1", "OLT_RPC_TOKEN": "x" * 32}), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_migrate_start") as rpc:
            response = self.client.post("/api/copy/write", json=bad)
        self.assertEqual(response.status_code, 400)
        rpc.assert_not_called()

    def test_rpc_unavailable_returns_503_without_legacy_fallback(self):
        with patch.dict(os.environ, {"OLT_RPC_COPY_WRITE": "1", "OLT_RPC_TOKEN": "x" * 32}), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_migrate_start",
                   side_effect=OSError("socket unavailable")), \
             patch("routes.copy_onu.get_olt_config",
                   side_effect=AssertionError("must not fall back to Flask")):
            response = self.client.post("/api/copy/write", json=self.payload)
        self.assertEqual(response.status_code, 503)

    def test_operation_id_is_generated_when_client_does_not_supply_one(self):
        payload = {k: v for k, v in self.payload.items() if k != "operation_id"}
        with patch.dict(os.environ, {"OLT_RPC_COPY_WRITE": "1", "OLT_RPC_TOKEN": "x" * 32}), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_migrate_start",
                   return_value={"task_id": "generated-task", "state": "queued"}) as rpc:
            response = self.client.post("/api/copy/write", json=payload)
        self.assertEqual(response.status_code, 200)
        operation_id = rpc.call_args.args[0]["operation_id"]
        self.assertRegex(operation_id, re.compile(r"^[0-9a-f]{32}$"))



# ══ From test_stage5b_delta4d5d_a.py ═════════════════════════════════════════════

class Delta4D5DApiV1RpcTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {"X-API-Key": "test"}
        self.enterContext(patch(
            "routes.api_v1._resolve_api_key", return_value={"role": "user"}))

    def test_onu_search_uses_typed_rpc_and_preserves_response(self):
        expected = {"found": ["gpon-onu_1/2/3:4"], "raw": "private cli"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.search_by_sn",
                  return_value=expected) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.get(
                "/api/v1/onu/OLT-A/search?sn=ZTEGC12345678", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"], {
            "sn": "ZTEGC12345678", "found": ["gpon-onu_1/2/3:4"]})
        rpc.assert_called_once_with("OLT-A", "ZTEGC12345678")

    def test_onu_eth_uses_typed_rpc_and_returns_only_interfaces(self):
        expected = {"eth_ifaces": [{"port": "eth_0/1", "status": "up"}],
                    "raw": "private cli"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.eth",
                  return_value=expected) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.get(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:4/eth", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"], expected["eth_ifaces"])
        rpc.assert_called_once_with("OLT-A", "gpon-onu_1/2/3:4")

    def test_profiles_uses_typed_rpc_and_preserves_source(self):
        expected = {"profiles": ["PPPOE", "IPTV"], "source": "oxidized"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.reg_profiles",
                  return_value=expected) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.get(
                "/api/v1/olt/OLT-A/profiles", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"], expected["profiles"])
        self.assertEqual(response.json["source"], "oxidized")
        rpc.assert_called_once_with("OLT-A")

    def test_olt_state_uses_typed_rpc_and_preserves_filter_summary(self):
        expected = {"states": [
            {"idx": "1/2/3:4", "phase": "working", "sn": "ZTEGC12345678"},
            {"idx": "1/2/3:5", "phase": "LOS", "sn": "ZTEGC12345679"},
        ]}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.state_all",
                  return_value=expected) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.get(
                "/api/v1/olt/OLT-A/state?phase=working", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"]["count"], 1)
        self.assertEqual(response.json["data"]["states"][0]["onu_addr"],
                         "gpon-onu_1/2/3:4")
        self.assertEqual(response.json["data"]["summary"], {"working": 1})
        rpc.assert_called_once_with("OLT-A")

    def test_rpc_failure_does_not_fall_back_to_direct_olt_access(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.eth",
                  side_effect=OSError("service down")),
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("must not fall back")),
        ):
            response = self.client.get(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:4/eth", headers=self.headers)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json["error"], "Internal server error")



# ══ From test_stage5b_delta4d5d_b.py ═════════════════════════════════════════════

class Delta4D5DBRegistrationRpcTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {"X-API-Key": "test"}
        self.enterContext(patch(
            "routes.api_v1._resolve_api_key",
            return_value={"role": "user", "name": "test-key"}))

    def test_register_auto_manual_vlan_matches_plan_and_rpc(self):
        detected = dict(onu_type='CDATA', line_profile='CDATA',
                        service_profile='CDATA-bridge', vlan='100')
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("routes.api_v1._reg_auto_cooldown", return_value=0),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.reg_detect", return_value=detected),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_register",
                  return_value={"state": "completed", "http_status": 200,
                                "body": {"onu_iface": "gpon-onu_1/2/3:4"}}) as rpc,
        ):
            for vlan in ('100', '201'):
                for dry_run in (True, False):
                    rpc.reset_mock()
                    response = self.client.post(
                        "/api/v1/onu/OLT-A/register-auto",
                        json=dict(olt_port='gpon-olt_1/2/3', sn='GPON12345678', lead=4,
                                  type='CDATA', vlan=vlan, dry_run=dry_run), headers=self.headers)
                    self.assertEqual(response.status_code, 200, response.data)
                    plan = response.get_json()['data']['plan']
                    self.assertEqual(plan['service_profile'], '' if vlan == '201' else 'CDATA-bridge')
                    self.assertEqual(plan.get('simple_profile', False), vlan == '201')
                    if dry_run:
                        rpc.assert_not_called()
                    else:
                        for key in ('service_profile', 'simple_profile', 'line_profile', 'vlan'):
                            self.assertEqual(rpc.call_args.args[0].get(key), plan.get(key))

    def test_registration_uses_existing_typed_rpc(self):
        body = {"result": "registered", "onu_iface": "gpon-onu_1/2/3:4",
                "onu_type": "CDATA", "olt_port": "gpon-olt_1/2/3",
                "lead": 4, "vlan": "100", "service_profile": "",
                "line_profile": "ZTEG-F620G"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("routes.reg._detect_line_profile", return_value="ZTEG-F620G"),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_register",
                  return_value={"state": "completed", "http_status": 200,
                                "body": body}) as rpc,
            patch("routes.reg._do_register",
                  side_effect=AssertionError("Flask must not execute registration")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/register",
                json={"olt_port": "gpon-olt_1/2/3", "sn": "ZTEGC12345678",
                      "vlan": "100", "lead": 4},
                headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"]["onu_iface"], "gpon-onu_1/2/3:4")
        self.assertEqual(response.json["data"]["olt"], "OLT-A")
        self.assertRegex(response.json["data"]["operation_id"], r"^[a-f0-9]{32}$")
        params = rpc.call_args.args[0]
        self.assertEqual(params["olt"], "OLT-A")
        self.assertEqual(params["sn"], "ZTEGC12345678")
        self.assertEqual(params["user"], "apikey:test-key")
        self.assertEqual(params["operation_id"], response.json["data"]["operation_id"])

    def test_uncertain_registration_returns_operation_id_without_retry(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("routes.reg._detect_line_profile", return_value="ZTEG-F620G"),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_register",
                  return_value={"state": "uncertain",
                                "message": "verify OLT before retry"}) as rpc,
            patch("routes.reg._do_register",
                  side_effect=AssertionError("must not fall back")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/register",
                json={"olt_port": "gpon-olt_1/2/3", "sn": "ZTEGC12345678",
                      "vlan": "100"},
                headers=self.headers)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["state"], "uncertain")
        self.assertIn("operation_id", response.json)
        rpc.assert_called_once()

    def test_operation_status_endpoint_uses_existing_rpc(self):
        expected = {"operation_id": "operation-1234", "state": "running"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_operation_status",
                  return_value=expected) as rpc,
        ):
            response = self.client.get(
                "/api/v1/onu/operation/operation-1234", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"], expected)
        rpc.assert_called_once_with("operation-1234")

    def test_replace_routes_through_typed_rpc(self):
        body = {"result": "registered", "onu_iface": "gpon-onu_1/2/3:4",
                "onu_type": "CDATA", "olt_port": "gpon-olt_1/2/3",
                "lead": 4, "vlan": "100", "service_profile": "",
                "line_profile": "ZTEG-F620G"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("routes.reg._detect_line_profile", return_value="ZTEG-F620G"),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_register",
                  return_value={"state": "completed", "http_status": 200,
                                "body": body}) as rpc,
            patch("routes.reg._do_register",
                  side_effect=AssertionError("must not bypass RPC")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/register",
                json={"olt_port": "gpon-olt_1/2/3", "sn": "ZTEGC12345678",
                      "vlan": "100", "lead": 4, "replace": True},
                headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(rpc.call_args.args[0]["replace"])



# ══ From test_stage5b_delta4d5d_c.py ═════════════════════════════════════════════

class Delta4D5DActionsValidationTests(unittest.TestCase):
    def test_onu_action_validation_derives_port_and_id(self):
        data, opid = _validate_action({
            "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
            "action": "reboot", "user": "operator",
            "operation_id": "onu-action-0001",
        }, "onu")
        self.assertEqual(opid, "onu-action-0001")
        self.assertEqual(data["olt_port"], "gpon-olt_1/2/3")
        self.assertEqual(data["onu_id"], 17)

    def test_port_action_validation_rejects_command_injection(self):
        with self.assertRaises(ValueError):
            _validate_action({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3\nwrite",
                "action": "reset", "user": "operator",
                "operation_id": "port-action-001",
            }, "port")

    def test_flap_is_not_accepted_as_single_rpc_action(self):
        with self.assertRaises(ValueError):
            _validate_action({
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "flap", "user": "operator",
                "operation_id": "onu-action-0002",
            }, "onu")


class Delta4D5DActionsLedgerTests(unittest.TestCase):
    def test_action_is_idempotent_and_conflicting_reuse_is_rejected(self):
        async def run():
            ledger = OperationLedger()
            params = {
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "reboot", "user": "operator",
                "operation_id": "onu-action-0003",
            }
            with patch("olt_rpc.actions._run_action_sync",
                       return_value={"http_status": 200, "result": "reboot accepted"}) as execute:
                first = await execute_action(params, ledger, target="onu")
                second = await execute_action(params, ledger, target="onu")
                self.assertEqual(first["state"], "completed")
                self.assertEqual(second["state"], "completed")
                self.assertTrue(second["deduplicated"])
                execute.assert_called_once()
            changed = {**params, "action": "delete"}
            with self.assertRaises(OperationConflict):
                await execute_action(changed, ledger, target="onu")
        asyncio.run(run())

    def test_action_handler_registration_is_allowlisted(self):
        handlers = build_handlers(SimpleNamespace())
        self.assertIn("onu.action", handlers)
        self.assertIn("port.action", handlers)
        self.assertTrue(set(handlers).issubset(ALLOWED_METHODS))


class Delta4D5DActionsApiTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {"X-API-Key": "test"}
        self.enterContext(patch(
            "routes.api_v1._resolve_api_key",
            return_value={"role": "user", "name": "action-test"}))

    def test_onu_action_uses_rpc_and_never_opens_flask_olt_connection(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_action",
                  return_value={"state": "completed", "result": "reboot accepted"}) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action",
                json={"action": "reboot"}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "reboot accepted")
        self.assertRegex(response.json["operation_id"], r"^[a-f0-9]{32}$")
        rpc.assert_called_once()
        self.assertEqual(rpc.call_args.args[0]["action"], "reboot")

    def test_port_action_uses_rpc_and_never_opens_flask_olt_connection(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.port_action",
                  return_value={"state": "completed", "result": "port reset"}) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.post(
                "/api/v1/port/OLT-A/action",
                json={"port": "gpon-olt_1/2/3", "action": "reset"},
                headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "port reset")
        rpc.assert_called_once()
        self.assertEqual(rpc.call_args.args[0]["olt_port"], "gpon-olt_1/2/3")

    def test_uncertain_action_returns_operation_id_without_retry(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_action",
                  return_value={"state": "uncertain", "message": "verify OLT"}),
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("must not fall back")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action",
                json={"action": "reboot"}, headers=self.headers)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["state"], "uncertain")
        self.assertIn("operation_id", response.json)

    def test_flap_uses_compound_rpc(self):
        with patch.dict(os.environ, {
            "OLT_RPC_ROUTING": "1",
            "OLT_RPC_TOKEN": "t" * 32
        }), patch(
            "olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_flap",
            return_value={
                "state": "completed",
                "result": "lock/unlock OK"
            }
        ) as rpc:
            response = self.client.post(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action",
                json={"action": "flap", "ports": "1,2"},
                headers=self.headers
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "lock/unlock OK")
        rpc.assert_called_once()



# ══ From test_stage5b_delta4d5d_c2.py ═════════════════════════════════════════════

class Delta4D5DC2FlapValidationTests(unittest.TestCase):
    def params(self):
        return {
            "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
            "ports": ["1", "3"], "user": "operator",
            "operation_id": "onu-flap-0001",
        }

    def test_validates_port_allowlist_and_deduplicates(self):
        data, opid = _validate_flap(self.params())
        self.assertEqual(opid, "onu-flap-0001")
        self.assertEqual(data["ports"], ["1", "3"])
        for ports in (["1", "1"], ["1\nwrite"], ["5"], [], ["1", "2", "3", "4", "1"]):
            with self.subTest(ports=ports), self.assertRaises(ValueError):
                _validate_flap({**self.params(), "ports": ports})

    def test_requires_valid_onu_and_operation_id(self):
        with self.assertRaises(ValueError):
            _validate_flap({**self.params(), "onu_addr": "gpon-onu_1/2/3:1\nwrite"})
        with self.assertRaises(ValueError):
            _validate_flap({**self.params(), "operation_id": "bad"})

    def test_validates_mode_and_no_unlock_alias(self):
        default_data, _ = _validate_flap(self.params())
        self.assertEqual(default_data["mode"], "flap")
        for mode in ("flap", "lock", "unlock"):
            with self.subTest(mode=mode):
                parsed, _ = _validate_flap({**self.params(), "mode": mode})
                self.assertEqual(parsed["mode"], mode)
        alias_data, _ = _validate_flap({**self.params(), "no_unlock": True})
        self.assertEqual(alias_data["mode"], "lock")
        for bad_mode in ("reset", 123, True):
            with self.subTest(bad_mode=bad_mode), self.assertRaises(ValueError):
                _validate_flap({**self.params(), "mode": bad_mode})
        for bad in ("true", "1", 1, 0):
            with self.subTest(no_unlock=bad), self.assertRaises(ValueError):
                _validate_flap({**self.params(), "no_unlock": bad})
        with self.assertRaises(ValueError):
            _validate_flap({**self.params(), "mode": "unlock", "no_unlock": True})


class Delta4D5DC2FlapRecoveryTests(unittest.TestCase):
    def _patch_runner(self, side_effect):
        return (
            patch("olt_driver.get_olt_config", return_value={
                "vendor": "zte", "prompt": "OLT#",
            }),
            patch("olt_driver.cmd", return_value="configure terminal"),
            patch("olt_driver.olt_run_write", side_effect=side_effect),
            patch("routes.diag._raise_if_error"),
            patch("time.sleep"),
        )

    def test_unlock_is_attempted_even_when_lock_command_raises(self):
        calls = []
        def write(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 1:
                raise TimeoutError("lock timed out")
            return ["unlock accepted"]
        p = self._patch_runner(write)
        with p[0], p[1], p[2] as writer, p[3], p[4] as sleep:
            result = _run_flap_sync({
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "ports": ["1", "2"], "user": "operator",
            })
        self.assertEqual(writer.call_count, 2)
        self.assertEqual(result["http_status"], 502)
        self.assertIn("unlock was attempted", result["message"])
        self.assertEqual(len(calls[0]), 6)
        self.assertIn("state lock", str(calls[0]))
        self.assertIn("state unlock", str(calls[1]))
        sleep.assert_called_once_with(1)

    def test_unlock_failure_is_reported_as_uncertain_server_failure(self):
        def write(*args, **kwargs):
            if write.calls == 0:
                write.calls += 1
                return ["lock accepted"]
            raise TimeoutError("unlock timed out")
        write.calls = 0
        p = self._patch_runner(write)
        with p[0], p[1], p[2], p[3], p[4]:
            result = _run_flap_sync({
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "ports": ["4"], "user": "operator",
            })
        self.assertEqual(result["http_status"], 500)
        self.assertIn("unlock failed", result["message"])

    def test_lock_mode_only_sends_lock_without_sleep_or_unlock(self):
        calls = []
        def write(*args, **kwargs):
            calls.append(args[1])
            return ["lock accepted"]
        p = self._patch_runner(write)
        with p[0], p[1], p[2] as writer, p[3], p[4] as sleep:
            result = _run_flap_sync({
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "ports": ["1", "2"], "mode": "lock", "user": "operator",
            })
        self.assertEqual(result["http_status"], 200)
        self.assertEqual(writer.call_count, 1)
        self.assertIn("state lock", str(calls[0]))
        self.assertNotIn("state unlock", str(calls[0]))
        sleep.assert_not_called()

    def test_lock_mode_failure_does_not_attempt_unlock(self):
        p = self._patch_runner(TimeoutError("lock timed out"))
        with p[0], p[1], p[2] as writer, p[3], p[4] as sleep:
            result = _run_flap_sync({
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "ports": ["1"], "mode": "lock", "user": "operator",
            })
        self.assertEqual(result["http_status"], 502)
        self.assertEqual(writer.call_count, 1)
        self.assertNotIn("unlock", result["message"].lower())
        sleep.assert_not_called()

    def test_unlock_mode_only_sends_unlock_without_sleep_or_lock(self):
        calls = []
        def write(*args, **kwargs):
            calls.append(args[1])
            return ["unlock accepted"]
        p = self._patch_runner(write)
        with p[0], p[1], p[2] as writer, p[3], p[4] as sleep:
            result = _run_flap_sync({
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "ports": ["1", "3"], "mode": "unlock", "user": "operator",
            })
        self.assertEqual(result["http_status"], 200)
        self.assertEqual(writer.call_count, 1)
        self.assertIn("state unlock", str(calls[0]))
        self.assertNotIn("state lock", str(calls[0]))
        sleep.assert_not_called()

    def test_unlock_mode_failure_reports_502(self):
        p = self._patch_runner(TimeoutError("unlock timed out"))
        with p[0], p[1], p[2] as writer, p[3], p[4] as sleep:
            result = _run_flap_sync({
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "ports": ["1"], "mode": "unlock", "user": "operator",
            })
        self.assertEqual(result["http_status"], 502)
        self.assertEqual(writer.call_count, 1)
        self.assertIn("unlock failed", result["message"])
        sleep.assert_not_called()


class Delta4D5DC2FlapApiTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {"X-API-Key": "test"}
        self.enterContext(patch(
            "routes.api_v1._resolve_api_key",
            return_value={"role": "user", "name": "flap-test"}))

    def test_api_v1_flap_uses_rpc_and_never_opens_flask_olt_connection(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_flap",
                  return_value={"state": "completed", "result": "lock/unlock OK"}) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action",
                json={"action": "flap", "ports": ["1", "3"]},
                headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "lock/unlock OK")
        self.assertRegex(response.json["operation_id"], r"^[a-f0-9]{32}$")
        params = rpc.call_args.args[0]
        self.assertEqual(params["ports"], ["1", "3"])
        self.assertEqual(params["onu_addr"], "gpon-onu_1/2/3:17")
        self.assertEqual(params["mode"], "flap")

    def test_api_v1_flap_forwards_modes_and_no_unlock_alias(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_flap",
                  return_value={"state": "completed", "result": "OK"}) as rpc,
        ):
            r_lock = self.client.post(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action",
                json={"action": "flap", "ports": ["1"], "mode": "lock"},
                headers=self.headers)
            r_unlock = self.client.get(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action?action=flap&ports=2&mode=unlock",
                headers=self.headers)
            r_alias = self.client.get(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action?action=flap&ports=2&no_unlock=1",
                headers=self.headers)
            r_bad = self.client.get(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action?action=flap&ports=2&mode=bad",
                headers=self.headers)
            r_conflict = self.client.post(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action",
                json={"action": "flap", "ports": ["1"], "mode": "unlock", "no_unlock": True},
                headers=self.headers)
        self.assertEqual(r_lock.status_code, 200)
        self.assertEqual(r_unlock.status_code, 200)
        self.assertEqual(r_alias.status_code, 200)
        self.assertEqual(r_bad.status_code, 400)
        self.assertEqual(r_conflict.status_code, 400)
        self.assertEqual(
            [c.args[0]["mode"] for c in rpc.call_args_list],
            ["lock", "unlock", "lock"],
        )


class Delta4D5DC2FlapLedgerTests(unittest.TestCase):
    def test_flap_uses_idempotent_operation_ledger(self):
        async def run():
            ledger = OperationLedger()
            params = {
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "ports": ["1", "2"], "user": "operator",
                "operation_id": "onu-flap-0002",
            }
            with patch("olt_rpc.actions._run_flap_sync",
                       return_value={"http_status": 200, "result": "lock/unlock OK"}) as runner:
                first = await onu_flap(params, ledger)
                second = await onu_flap(params, ledger)
                self.assertEqual(first["state"], "completed")
                self.assertTrue(second["deduplicated"])
                runner.assert_called_once()
                with self.assertRaises(OperationConflict):
                    await onu_flap({**params, "mode": "lock"}, ledger)
                with self.assertRaises(OperationConflict):
                    await onu_flap({**params, "mode": "unlock"}, ledger)
        asyncio.run(run())

    def test_flap_rpc_handler_is_registered_and_allowlisted(self):
        handlers = build_handlers(object())
        self.assertIn("onu.flap", handlers)
        self.assertTrue(set(handlers).issubset(ALLOWED_METHODS))



# ══ From test_stage5b_delta4d5d_c3.py ═════════════════════════════════════════════

class Delta4D5DC3DiagRoutesTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(diag_bp)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["user"] = "operator"
        self.cfg = {"host": "192.0.2.10", "prompt": "#", "vendor": "zte",
                    "cmds": {"conf_t": "conf t", "write": "write"}}
        self.enterContext(patch("connection_manager.host_is_down", return_value=None))
        self.enterContext(patch("routes.diag.get_olt_config", return_value=self.cfg))

    def test_save_allows_a_minute_on_both_transports(self):
        from olt_rpc.actions import _run_action_sync, _validate_action
        from olt_rpc.adapter import OltReadOnlyRpcAdapter

        adapter = OltReadOnlyRpcAdapter(token="t" * 32)
        for action, timeout, rpc_timeout in (("save", 90, 120), ("reset", 30, 90)):
            params = {"olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                      "olt_port": "gpon-olt_1/2/3", "action": action,
                      "operation_id": "test-action-0001", "user": "operator"}
            with (patch("routes.diag.olt_rpc_route_enabled", return_value=False),
                  patch("routes.diag.audit"),
                  patch("routes.diag.olt_run_write", return_value=["ok"]) as write):
                response = self.client.post("/api/diag/port_action", json=params)
                self.assertEqual(response.status_code, 200)
                write.assert_called_once()
                self.assertEqual(write.call_args.args[2], timeout)
                self.assertTrue(write.call_args.kwargs["checked"])

            for target in ("onu", "port"):
                data, _ = _validate_action(params, target)
                with (patch.object(adapter, "_call") as call,
                      patch("olt_driver.get_olt_config", return_value=self.cfg),
                      patch("logger.audit"),
                      patch("olt_driver.olt_run_write", return_value=["ok"]) as write):
                    getattr(adapter, target + "_action")(params)
                    call.assert_called_once_with(target + ".action", params, timeout=rpc_timeout)
                    _run_action_sync(data)
                    write.assert_called_once()
                    self.assertEqual(write.call_args.args[2], timeout)
                    self.assertTrue(write.call_args.kwargs["checked"])

    def test_legacy_port_action_uses_onu_action_rpc(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_action",
                  return_value={"state": "completed", "result": "reboot accepted"}) as rpc,
            patch("routes.diag.olt_run_write",
                  side_effect=AssertionError("Flask must not write to OLT")),
        ):
            response = self.client.post("/api/diag/port_action", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "reboot",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "reboot accepted")
        params = rpc.call_args.args[0]
        self.assertEqual(params["action"], "reboot")
        self.assertEqual(params["onu_addr"], "gpon-onu_1/2/3:17")
        self.assertEqual(params["user"], "operator")
        self.assertRegex(params["operation_id"], r"^[a-f0-9]{32}$")

    def test_legacy_port_action_rejects_unknown_action_before_rpc(self):
        with patch.dict(os.environ, {
                "OLT_RPC_ROUTING": "1",
                "OLT_RPC_TOKEN": "t" * 32,
            }), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_action") as rpc:
            response = self.client.post("/api/diag/port_action", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "raw_cli",
            })
        self.assertEqual(response.status_code, 400)
        rpc.assert_not_called()

    def test_diag_flap_forwards_modes_and_rejects_invalid_value(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_flap",
                  return_value={"state": "completed", "result": "OK"}) as rpc,
        ):
            lock_resp = self.client.post("/api/diag/port_action", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "flap", "ports": ["1", "2"], "mode": "lock",
            })
            unlock_resp = self.client.post("/api/diag/port_action", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "flap", "ports": ["1"], "mode": "unlock",
            })
            bad_resp = self.client.post("/api/diag/port_action", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "flap", "ports": ["1"], "mode": "bad",
            })
        self.assertEqual(lock_resp.status_code, 200)
        self.assertEqual(unlock_resp.status_code, 200)
        self.assertEqual(bad_resp.status_code, 400)
        self.assertEqual(
            [c.args[0]["mode"] for c in rpc.call_args_list],
            ["lock", "unlock"],
        )

    def test_legacy_port_action_preserves_uncertain_outcome(self):
        with patch.dict(os.environ, {
            "OLT_RPC_ROUTING": "1",
            "OLT_RPC_TOKEN": "t" * 32
        }), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_action",
                   return_value={"state": "uncertain", "message": "verify OLT"}):
            response = self.client.post("/api/diag/port_action", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "delete",
            })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["state"], "uncertain")
        self.assertIn("operation_id", response.json)

    def test_port_delete_selected_onus_uses_delete_rpc(self):
        with (
            patch.dict(os.environ, {
                "OLT_RPC_ROUTING": "1",
                "OLT_RPC_TOKEN": "t" * 32,
            }),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_delete",
                  return_value={"state": "completed", "deleted": [1, 5],
                                "output": "deleted"}) as rpc,
            patch("routes.diag.olt_run_write",
                  side_effect=AssertionError("Flask must not write to OLT")),
        ):
            response = self.client.post("/api/diag/port_delete_onu", json={
                "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                "onu_nums": [1, 5],
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], [1, 5])
        params = rpc.call_args.args[0]
        self.assertEqual(params["onu_nums"], ["1", "5"])
        self.assertFalse(params["clear_all"])
        self.assertRegex(params["operation_id"], r"^[a-f0-9]{32}$")

    def test_port_delete_clear_all_uses_typed_rpc(self):
        with (
            patch.dict(os.environ, {
                "OLT_RPC_ROUTING": "1",
                "OLT_RPC_TOKEN": "t" * 32,
            }),
            patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_delete",
                  return_value={"state": "completed", "deleted": "all",
                                "output": "cleared"}) as rpc,
            patch("routes.diag.olt_run_write",
                  side_effect=AssertionError("Flask must not write to OLT")),
        ):
            response = self.client.post("/api/diag/port_delete_onu", json={
                "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                "onu_nums": [], "clear_all": True,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "all")
        params = rpc.call_args.args[0]
        self.assertTrue(params["clear_all"])
        self.assertEqual(params["onu_nums"], [])

    def test_port_delete_uncertain_result_is_not_retried(self):
        with patch.dict(os.environ, {
                "OLT_RPC_ROUTING": "1",
                "OLT_RPC_TOKEN": "t" * 32,
            }), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_delete",
                   return_value={"state": "uncertain", "message": "verify OLT"}):
            response = self.client.post("/api/diag/port_delete_onu", json={
                "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                "onu_nums": [2],
            })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["state"], "uncertain")


class Delta4D5DC3DeleteServiceTests(unittest.TestCase):
    def test_clear_all_builds_clear_command_inside_service(self):
        async def run():
            ledger = OperationLedger()
            cfg = {"prompt": "#"}
            outputs = ["clear accepted"]
            with (
                patch("olt_driver.get_olt_config", return_value=cfg),
                patch("olt_driver.cmd", return_value="conf t"),
                patch("olt_driver.olt_run_write", return_value=outputs) as write,
                patch("logger.audit"),
            ):
                result = await delete_onu({
                    "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                    "onu_nums": [], "clear_all": True, "user": "operator",
                    "operation_id": "clear-all-0001",
                }, ledger)
            self.assertEqual(result["state"], "completed")
            commands = write.call_args.args[1]
            self.assertIn(("clear", "#"), commands)
            self.assertFalse(any(str(cmd[0]).startswith("no onu ") for cmd in commands))
        asyncio.run(run())

    def test_clear_all_and_explicit_ids_cannot_be_mixed(self):
        async def run():
            with self.assertRaises(ValueError):
                await delete_onu({
                    "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                    "onu_nums": [1], "clear_all": True, "user": "operator",
                    "operation_id": "clear-all-0002",
                }, OperationLedger())
        asyncio.run(run())

    def test_delete_ledger_deduplicates_same_operation(self):
        async def run():
            ledger = OperationLedger()
            params = {
                "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                "onu_nums": [1], "clear_all": False, "user": "operator",
                "operation_id": "delete-onu-0001",
            }
            with (
                patch("olt_driver.get_olt_config", return_value={"prompt": "#"}),
                patch("olt_driver.cmd", return_value="conf t"),
                patch("olt_driver.olt_run_write", return_value=["deleted"]) as write,
                patch("logger.audit"),
            ):
                first = await delete_onu(params, ledger)
                second = await delete_onu(params, ledger)
            self.assertEqual(first["state"], "completed")
            self.assertTrue(second["deduplicated"])
            write.assert_called_once()
        asyncio.run(run())



# ══ From test_stage5b_delta4d5d_d1.py ═════════════════════════════════════════════

class Delta4D5DD1ValidationTests(unittest.TestCase):
    def test_port_read_validation(self):
        self.assertEqual(_validate_port_reads({"olt": "OLT-A", "olt_port": "gpon-olt_1/2/3"}),
                         ("OLT-A", "gpon-olt_1/2/3"))
        for params in (
            {"olt": "OLT-A;write", "olt_port": "gpon-olt_1/2/3"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/2/3;write"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/2"},
            [],
        ):
            with self.subTest(params=params), self.assertRaises(ValueError):
                _validate_port_reads(params)

    def test_port_read_handlers_dispatch_to_sync_worker(self):
        async def run():
            with patch("olt_rpc.port_reads._port_state_sync",
                       return_value={"states": [{"idx": "1/2/3:1"}], "source": "snmp"}) as state, \
                 patch("olt_rpc.port_reads._port_signals_sync",
                       return_value={"entries": [{"onu_iface": "gpon-onu_1/2/3:1"}],
                                     "source": "snmp"}) as signals:
                a = await port_state({"olt": "OLT-A", "olt_port": "gpon-olt_1/2/3"})
                b = await port_signals({"olt": "OLT-A", "olt_port": "gpon-olt_1/2/3"})
            self.assertEqual(a["source"], "snmp")
            self.assertEqual(b["source"], "snmp")
            state.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")
            signals.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")
        asyncio.run(run())


class Delta4D5DD1UnconfiguredTests(unittest.TestCase):
    def test_unconfigured_validates_olt(self):
        async def run():
            with self.assertRaises(ValueError):
                await unconfigured({"olt": "bad;name"})
        asyncio.run(run())

    def test_unconfigured_uses_snmp_and_maps_models(self):
        async def run():
            fake_snmp = types.ModuleType("snmp")
            fake_snmp.snmp_uncfg_onus_sync = lambda *a, **k: [
                {"sn": "ZTEG12345678", "pon_port": "1/2/3",
                 "model": "F670L", "version": "V1"}
            ]
            with patch.dict(sys.modules, {"snmp": fake_snmp}), \
                 patch("olt_driver.get_olt_config", return_value={
                     "vendor": "zte", "community": "public", "host": "192.0.2.1"}), \
                 patch("db.load_settings", return_value={"onu_model_map": []}), \
                 patch("parsers.resolve_onu_type", return_value="F670L"):
                result = await unconfigured({"olt": "OLT-A"})
            self.assertEqual(result["source"], "snmp")
            self.assertEqual(result["onus"][0]["sn"], "ZTEG12345678")
            self.assertEqual(result["onus"][0]["port"], "gpon-olt_1/2/3")
            self.assertEqual(result["onus"][0]["suggested_type"], "F670L")
        asyncio.run(run())

    def test_c620_empty_snmp_result_is_authoritative(self):
        async def run():
            fake_snmp = types.ModuleType("snmp")
            fake_snmp.snmp_uncfg_onus_sync = lambda *a, **k: []
            with patch.dict(sys.modules, {"snmp": fake_snmp}), \
                 patch("olt_driver.get_olt_config", return_value={
                     "vendor": "zte_c620", "community": "public", "host": "192.0.2.1"}), \
                 patch("db.load_settings", return_value={"onu_model_map": []}), \
                 patch("olt_driver.olt_run",
                       side_effect=AssertionError("C620 empty SNMP must not fall back to Telnet")):
                result = await unconfigured({"olt": "OLT-A"})
            self.assertEqual(result, {"onus": [], "source": "snmp"})
        asyncio.run(run())


class Delta4D5DD1RegistrationTests(unittest.TestCase):
    def test_handlers_registered_and_allowlisted(self):
        handlers = build_handlers(object())
        for method in ("diagnostics.port_state", "diagnostics.port_signals", "diagnostics.port_admin",
                       "reg.unconfigured"):
            self.assertIn(method, handlers)
            self.assertIn(method, ALLOWED_METHODS)
        self.assertTrue(set(handlers).issubset(ALLOWED_METHODS))


class Delta4D5DD1RouteTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(diag_bp)
        app.register_blueprint(reg_bp)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["user"] = "operator"

    def test_port_admin_resolves_verified_interface_and_reads_only_if_admin_status(self):
        import snmp
        from olt_service.diag_cache import diag_cache
        diag_cache.clear()
        self.addCleanup(diag_cache.clear)
        cfg = {"vendor": "zte", "host": "192.0.2.10", "community": "test"}
        params = {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/6"}
        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "flask", "OLT_RPC_STATE_DIAGNOSTICS": "0"}), \
             patch("olt_driver.get_olt_config", return_value=cfg), patch("snmp._session") as session:
            agent = session.return_value.__aenter__.return_value
            agent.get = AsyncMock()
            agent.get_many = AsyncMock(return_value={
                f"{snmp.OID_IF_NAME}.268436736": b"gpon_1/1/6",
                f"{snmp.OID_IF_DESCR}.268502528": b"gpon-olt_1/2/7",
            })
            for value, expected in ((2, 2), (1, 1), (3, None)):
                diag_cache.clear()
                agent.get.reset_mock()
                agent.get.side_effect = [b"ZTE ZXA10 C320", value]
                result = self.client.post("/api/diag/snmp/port_admin", json=params)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json, {"ifindex": 268436736, "if_admin_status": expected})
                self.assertEqual(agent.get.await_args_list, [
                    call(snmp.OID_SYS_DESCR), call("1.3.6.1.2.1.2.2.1.7.268436736")])
            diag_cache.clear()
            agent.get.side_effect = TimeoutError()
            self.assertEqual(self.client.post("/api/diag/snmp/port_admin", json=params).status_code, 503)

    def test_port_admin_discovery_and_model_guard(self):
        import snmp
        from olt_rpc.port_reads import port_admin
        from olt_service.diag_cache import diag_cache
        diag_cache.clear()
        self.addCleanup(diag_cache.clear)
        cfg = {"vendor": "huawei", "host": "192.0.2.10", "community": "test"}
        params = {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/6"}

        async def walk(base):
            yield f"{base}.1", b"gpon-onu_1/1/6:1"
            yield f"{base}.2", b"gpon-olt_1/1/60"
            yield f"{base}.99", b"gpon-olt_1/1/6"

        with patch("olt_driver.get_olt_config", return_value=cfg), patch("snmp._session") as session:
            self.assertEqual(asyncio.run(port_admin(params)), {"supported": False})
            session.assert_not_called()
            cfg["vendor"] = "zte"
            agent = session.return_value.__aenter__.return_value
            agent.get = AsyncMock(side_effect=[b"ZTE C600", b"ZTE C300", b"ZTE C320", 1, b"ZTE C320"])
            agent.get_many = AsyncMock(return_value={})
            agent.getbulk = walk
            for _ in range(2):
                diag_cache.clear()
                self.assertEqual(asyncio.run(port_admin(params)), {"supported": False})
            agent.get_many.assert_not_awaited()
            diag_cache.clear()
            self.assertEqual(asyncio.run(port_admin(params)), {"ifindex": 99, "if_admin_status": 1})
            self.assertEqual(agent.get.await_args, call(snmp.OID_IF_ADMIN_STATUS + ".99"))
            params["olt_port"] = "gpon-olt_1/1/8"
            self.assertIsNone(asyncio.run(port_admin(params))["if_admin_status"])
            self.assertEqual(agent.get.await_args, call(snmp.OID_SYS_DESCR))

    def test_c620_admin_excludes_uplinks_and_onu_from_single_and_all_reads(self):
        import snmp
        from olt_rpc.port_reads import port_admin
        from olt_service.diag_cache import diag_cache
        diag_cache.clear()
        self.addCleanup(diag_cache.clear)
        cfg = {"vendor": "zte_c620", "host": "192.0.2.10", "community": "test"}
        gpon = {base + port: f"gpon_olt-1/{slot}/{port}" for slot, base in
                [(1, 285278464), (2, 285278720)] for port in range(1, 17)}
        uplinks = {base + port: f"xgei-1/{slot}/{port}" for slot, base in
                   [(4, 285279232), (5, 285279488)] for port in range(1, 5)}
        labels = {**gpon, **uplinks, 100: "gpon_onu-1/2/13:1", 101: "gpon_olt-1/2/13.2",
                  102: "vport-1/2/13.1:1"}
        values = {f"{snmp.OID_IF_NAME}.{idx}": name.encode() for idx, name in labels.items()}
        values[f"{snmp.OID_IF_DESCR}.285279234"] = b"gpon-olt_1/4/2"  # conflicting XGEI name wins
        stopped = {285278733, 285278734, 285278735}
        for idx in gpon:
            values[f"{snmp.OID_IF_ADMIN_STATUS}.{idx}"] = 2 if idx in stopped else 1

        async def walk(base):
            for oid, value in values.items():
                if oid.startswith(base + "."):
                    yield oid, value

        def batch(oids):
            return {oid: values[oid] for oid in oids if oid in values}

        with patch("olt_driver.get_olt_config", return_value=cfg), patch("snmp._session") as session:
            agent = session.return_value.__aenter__.return_value
            agent.getbulk = walk
            agent.get_many = AsyncMock(side_effect=batch)
            agent.get = AsyncMock(side_effect=values.__getitem__)
            rows = asyncio.run(port_admin({"olt": "OLT-A", "all_ports": True}))["ports"]
            self.assertEqual([p["ifindex"] for p in rows], sorted(gpon))
            self.assertEqual([p["olt_port"] for p in rows if p["if_admin_status"] == 2],
                             ["gpon-olt_1/2/13", "gpon-olt_1/2/14", "gpon-olt_1/2/15"])
            self.assertEqual(sum(p["if_admin_status"] == 1 for p in rows), 29)
            self.assertEqual([oid for req in agent.get_many.await_args_list for oid in req.args[0]],
                             [f"{snmp.OID_IF_ADMIN_STATUS}.{idx}" for idx in sorted(gpon)])
            diag_cache.clear()
            for port, expected in [("1/2/13", 2), ("1/2/16", 1), ("1/4/2", None)]:
                data = asyncio.run(port_admin({"olt": "OLT-A", "olt_port": "gpon-olt_" + port}))
                self.assertEqual(data["if_admin_status"], expected)
            self.assertEqual(agent.get.await_args_list, [call(f"{snmp.OID_IF_ADMIN_STATUS}.{idx}")
                                                         for idx in (285278733, 285278736)])
            diag_cache.clear()
            agent.get_many.side_effect = [TimeoutError(), values]
            rows = asyncio.run(port_admin({"olt": "OLT-A", "all_ports": True}))["ports"]
            self.assertTrue(all(p["if_admin_status"] is None for p in rows[:16]))
            self.assertEqual(sum(p["if_admin_status"] == 2 for p in rows), 3)
            with self.assertRaises(ValueError):
                asyncio.run(port_admin({"olt": "OLT-A", "all_ports": True, "olt_port": "gpon-olt_1/1/1"}))

    def test_c320_all_ports_keeps_missing_and_unknown_status_separate(self):
        import snmp
        from olt_service.diag_cache import diag_cache
        diag_cache.clear()
        self.addCleanup(diag_cache.clear)
        cfg = {"vendor": "zte", "host": "192.0.2.10", "community": "test"}

        async def walk(base):
            if base == snmp.OID_IF_DESCR:
                yield f"{base}.268436736", b"gpon_1/1/6"
                yield f"{base}.268436480", b"gpon-olt_1/1/5"
                yield f"{base}.268436224", b"gpon-olt_1/1/4"

        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "flask", "OLT_RPC_STATE_DIAGNOSTICS": "0"}), \
             patch("olt_driver.get_olt_config", return_value=cfg), patch("snmp._session") as session:
            agent = session.return_value.__aenter__.return_value
            agent.get = AsyncMock(return_value=b"ZXA10 C320")
            agent.getbulk = walk
            agent.get_many = AsyncMock(return_value={f"{snmp.OID_IF_ADMIN_STATUS}.268436736": 2,
                                                     f"{snmp.OID_IF_ADMIN_STATUS}.268436480": 3})
            r = self.client.post("/api/diag/snmp/port_admin", json={"olt": "OLT-A", "all_ports": True})
            self.assertEqual(r.status_code, 200)
            self.assertEqual([p["if_admin_status"] for p in r.json["ports"]], [None, None, 2])

    def test_port_admin_forces_rpc_in_service_mode(self):
        url = "/api/diag/snmp/port_admin"
        params = {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/6"}
        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "service", "OLT_RPC_TOKEN": "t" * 32}), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter._call", return_value={"if_admin_status": 2}) as rpc, \
             patch("olt_rpc.port_reads.read_port_admin") as local:
            self.assertEqual(self.client.post(url, json=dict(params, olt_port="bad")).status_code, 400)
            self.assertEqual(self.client.post(url, json=dict(params, all_ports=True)).status_code, 400)
            self.assertEqual(self.client.post(url, json={"olt": "OLT-A"}).status_code, 400)
            rpc.assert_not_called()
            self.assertEqual(self.client.post(url, json=params).json["if_admin_status"], 2)
            rpc.assert_called_once_with("diagnostics.port_admin", params, timeout=10.0)
            all_ports = {"olt": "OLT-A", "all_ports": True}
            rpc.return_value = {"ports": []}
            self.assertEqual(self.client.post(url, json=all_ports).json, {"ports": []})
            rpc.assert_called_with("diagnostics.port_admin", all_ports, timeout=30.0)
            rpc.side_effect = TimeoutError()
            self.assertEqual(self.client.post(url, json=params).status_code, 503)
            self.assertEqual(self.client.post(url, json=all_ports).status_code, 503)
            local.assert_not_called()

    def test_port_state_uses_rpc_when_enabled(self):
        with patch.dict("os.environ", {
            "OLT_RPC_STATE_DIAGNOSTICS": "1",
            "OLT_RPC_TOKEN": "t" * 32,
        }), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.port_state",
                   return_value={"states": [{"idx": "1/2/3:1"}]}) as rpc, \
             patch("routes.diag.get_olt_config",
                   side_effect=AssertionError("Flask must not resolve OLT config")):
            response = self.client.post("/api/diag/port_state", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["states"][0]["idx"], "1/2/3:1")
        rpc.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")

    def test_port_signals_uses_rpc_when_enabled(self):
        with patch.dict("os.environ", {
            "OLT_RPC_STATE_DIAGNOSTICS": "1",
            "OLT_RPC_TOKEN": "t" * 32,
        }), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.port_signals",
                   return_value={"entries": [{"onu_iface": "gpon-onu_1/2/3:1"}],
                                 "source": "snmp"}) as rpc, \
             patch("routes.diag.get_olt_config",
                   side_effect=AssertionError("Flask must not resolve OLT config")):
            response = self.client.post("/api/diag/port_signals", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["source"], "snmp")
        rpc.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")

    def test_reg_unconfigured_uses_rpc_when_enabled(self):
        with patch.dict("os.environ", {
            "OLT_RPC_REG_READS": "1",
            "OLT_RPC_TOKEN": "t" * 32,
        }), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.reg_unconfigured",
                   return_value={"onus": [{"sn": "ZTEG12345678"}],
                                 "source": "snmp"}) as rpc, \
             patch("routes.reg._uncfg_list",
                   side_effect=AssertionError("Flask must not perform OLT discovery")):
            response = self.client.post("/api/reg/unconfigured", json={"olt": "OLT-A"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["source"], "snmp")
        rpc.assert_called_once_with("OLT-A")



# ══ From test_stage5b_delta4d5d_d3b.py ═════════════════════════════════════════════

class Delta4D5DD3BSettingsRouteTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(settings_bp)
        self.client = app.test_client()
        self.old = {
            "olts": [{"name": "OLT-A", "host": "192.0.2.1",
                      "username": "old", "password": "old"}],
            "olt_credentials": {}, "olt_pool_size": 1,
            "rogue_enabled": False, "rogue_check_interval": 300,
            "oxidized": {"auto_sync": False},
        }
        self.new = {
            "olts": [{"name": "OLT-A", "host": "192.0.2.1",
                      "username": "new", "password": "new"}],
            "olt_credentials": {}, "olt_pool_size": 1,
            "rogue_enabled": True, "rogue_check_interval": 120,
            "oxidized": {"auto_sync": False},
        }

    def _post_patches(self, owner):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": owner, "OLT_RPC_TOKEN": "t" * 32,
        }))
        stack.enter_context(patch("auth.refresh_session", return_value={"role": "admin"}))
        stack.enter_context(patch("routes.settings.load_settings", return_value=self.old))
        stack.enter_context(patch("routes.settings.save_settings"))
        stack.enter_context(patch("routes.settings.invalidate_settings_cache"))
        stack.enter_context(patch("routes.settings.cm.stop_oxidized_timer"))
        return stack

    def test_service_owner_routes_runtime_changes_to_service_only(self):
        with self._post_patches("service"), \
             patch("routes.settings.cm.reset_olt_pool",
                   side_effect=AssertionError("Flask must not reset OLT pool")), \
             patch("routes.settings.cm.close_removed_olt_pools",
                   side_effect=AssertionError("Flask must not close OLT pool")), \
             patch("routes.settings.cm.stop_rogue_timer",
                   side_effect=AssertionError("Flask must not stop OLT timer")), \
             patch("routes.settings.cm.start_rogue_timer",
                   side_effect=AssertionError("Flask must not start OLT timer")), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.monitor_reconcile_pools",
                   return_value={"reset": ["192.0.2.1"], "closed": []}) as reconcile, \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.uncfg_configure",
                   return_value={"enabled": True, "interval": 120}) as configure:
            response = self.client.post("/api/settings", json=self.new)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        reconcile.assert_called_once_with()
        configure.assert_called_once_with()

    def test_service_owner_does_not_call_service_when_olt_settings_unchanged(self):
        unchanged = dict(self.old)
        unchanged["oxidized"] = {"auto_sync": False}
        with self._post_patches("service"), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.monitor_reconcile_pools") as reconcile, \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.uncfg_configure") as configure:
            response = self.client.post("/api/settings", json=unchanged)
        self.assertEqual(response.status_code, 200)
        reconcile.assert_not_called()
        configure.assert_not_called()

    def test_service_rpc_failure_reports_saved_settings_and_does_not_touch_local_manager(self):
        with self._post_patches("service"), \
             patch("routes.settings.cm.reset_olt_pool") as reset, \
             patch("routes.settings.cm.close_removed_olt_pools") as close, \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.monitor_reconcile_pools",
                   side_effect=OSError("service down")):
            response = self.client.post("/api/settings", json=self.new)
        self.assertEqual(response.status_code, 503)
        self.assertTrue(response.json["settings_saved"])
        reset.assert_not_called()
        close.assert_not_called()


class Delta4D5DD3BServiceHandlersTests(unittest.TestCase):
    def test_runtime_reconcile_handlers_are_registered_and_allowlisted(self):
        manager = types.SimpleNamespace(
            _olt_pools={"192.0.2.1": object(), "192.0.2.2": object()},
            reset_olt_pool=Mock(),
            close_pool_sync=Mock(),
            stop_rogue_timer=Mock(),
            start_rogue_timer=Mock(),
        )
        handlers = build_handlers(manager)
        for method in ("monitor.reconcile_pools", "uncfg.configure"):
            self.assertIn(method, handlers)
            self.assertIn(method, ALLOWED_METHODS)

    def test_reconcile_resets_current_and_closes_removed_service_pools(self):
        async def run():
            manager = types.SimpleNamespace(
                _olt_pools={"192.0.2.1": object(), "192.0.2.9": object()},
                reset_olt_pool=Mock(),
                close_pool_sync=Mock(),
                stop_rogue_timer=Mock(),
                start_rogue_timer=Mock(),
            )
            handlers = build_handlers(manager)
            with patch("db.load_settings", return_value={
                "olts": [{"host": "192.0.2.1"}]
            }):
                result = await handlers["monitor.reconcile_pools"]({})
            self.assertEqual(result["reset"], ["192.0.2.1"])
            self.assertEqual(result["closed"], ["192.0.2.9"])
            manager.reset_olt_pool.assert_called_once_with("192.0.2.1", restore=True)
            manager.close_pool_sync.assert_called_once_with("192.0.2.9")
        asyncio.run(run())

    def test_uncfg_configure_applies_service_owned_timer_settings(self):
        async def run():
            manager = types.SimpleNamespace(
                _olt_pools={},
                reset_olt_pool=Mock(),
                close_pool_sync=Mock(),
                stop_rogue_timer=Mock(),
                start_rogue_timer=Mock(),
            )
            handlers = build_handlers(manager)
            with patch.dict(os.environ, {"OLT_ENABLE_SERVICE_MONITORS": "1"}), \
                 patch("db.load_settings", return_value={
                     "rogue_enabled": True, "rogue_check_interval": 120
                 }):
                result = await handlers["uncfg.configure"]({})
            self.assertEqual(result, {"enabled": True, "interval": 120})
            manager.stop_rogue_timer.assert_called_once_with()
            manager.start_rogue_timer.assert_called_once_with(120)
        asyncio.run(run())

    def test_uncfg_configure_never_starts_when_service_monitors_disabled(self):
        async def run():
            manager = types.SimpleNamespace(
                _olt_pools={},
                reset_olt_pool=Mock(),
                close_pool_sync=Mock(),
                stop_rogue_timer=Mock(),
                start_rogue_timer=Mock(),
            )
            handlers = build_handlers(manager)
            with patch.dict(os.environ, {"OLT_ENABLE_SERVICE_MONITORS": "0"}):
                result = await handlers["uncfg.configure"]({})
            self.assertFalse(result["enabled"])
            manager.stop_rogue_timer.assert_called_once_with()
            manager.start_rogue_timer.assert_not_called()
        asyncio.run(run())



# ══ From test_stage5b_delta4d5d_d3c.py ═════════════════════════════════════════════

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
        for method in ("incidents.olt_enrichment", "incidents.port_offline_summary", "incidents.onus_working"):
            self.assertIn(method, handlers)
            self.assertIn(method, ALLOWED_METHODS)

    def test_onu_recovery_validates_interfaces_and_reads_only_phase_for_both_platforms(self):
        params = {"olt": "OLT-A", "ifaces": ["gpon-onu_1/2/3:5", "gpon-onu_1/2/3:7"]}
        with patch("snmp._session") as session, patch("olt_driver.get_olt_config") as get_cfg:
            for bad in ([], ["gpon-olt_1/2/3"], ["gpon-onu_1/2/259:5"], ["gpon-onu_1/2/3:5;"]):
                with self.assertRaises(ValueError):
                    asyncio.run(onus_working(params | {"ifaces": bad}))
            session.assert_not_called()
            client = AsyncMock()
            session.return_value.__aenter__.return_value = client
            for vendor, family, working, index in (("zte", "c300", 3, 0x10020300),
                                                   ("zte_c620", "c600", 4, 0x11010203)):
                get_cfg.return_value = {"vendor": vendor, "host": "192.0.2.1", "community": "test"}
                with patch("snmp._detect_platform", return_value=family):
                    client.get_many.side_effect = lambda oids: dict.fromkeys(oids, working)
                    self.assertEqual(asyncio.run(onus_working(params)), {"working": True})
                    oids, = client.get_many.call_args.args
                    self.assertEqual(len(oids), 2)
                    self.assertTrue(oids[0].endswith(f".{index}.5"))
                    self.assertTrue(oids[1].endswith(f".{index}.7"))
                    client.get_many.side_effect = lambda oids: {oids[0]: working}
                    self.assertEqual(asyncio.run(onus_working(params)), {"working": False})
            client.get.assert_not_called()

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
        }), patch("olt_rpc.incidents._host_alive", return_value=True):
            from olt_rpc.incidents import _enrich_sync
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

    def test_olt_enrichment_allows_non_gpon_ports_without_bad_request(self):
        self.assertEqual(_ports(["epon0/2", "epon0/2"]), ["epon0/2"])
        fake_driver = types.ModuleType("olt_driver")
        fake_driver.get_olt_config = lambda name: (_ for _ in ()).throw(ValueError("missing"))
        with patch.dict(sys.modules, {"olt_driver": fake_driver}):
            result = asyncio.run(olt_enrichment({
                "olt": "OLT_SNT_Tonus_BDCM", "ports": ["epon0/2"], "window_min": 15,
            }))
        self.assertEqual(result["reach"], "unknown_olt")
        self.assertIsNone(result["snmp"])

        fake_driver.get_olt_config = lambda name: {
            "host": "192.0.2.15", "community": "private", "vendor": "bdcom",
        }
        fake_snmp = types.ModuleType("snmp")
        fake_snmp.get_olt_offline_info_snmp_sync = Mock(
            side_effect=AssertionError("non-GPON port must not run GPON OLT-wide SNMP"))
        fake_snmp.get_port_offline_info_snmp_sync = Mock(
            side_effect=AssertionError("non-GPON port must not run GPON port SNMP"))
        with patch.dict(sys.modules, {"olt_driver": fake_driver, "snmp": fake_snmp}), \
             patch("olt_rpc.incidents._host_alive", return_value=True):
            result2 = asyncio.run(olt_enrichment({
                "olt": "OLT_SNT_Tonus_BDCM", "ports": ["epon0/2"], "window_min": 15,
            }))
        self.assertEqual(result2["reach"], "up")
        self.assertIsNone(result2["snmp"])


if __name__ == '__main__':
    unittest.main()
