"""Delta 4D5E-C: background and incident lifecycle ownership tests."""
from __future__ import annotations

import asyncio
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# The audit bundle intentionally omits deployment-only config.py and the
# telnetlib3 wheel. Lightweight import stubs let these unit tests exercise
# ownership/lifecycle boundaries without opening sockets or touching devices.
if "config" not in sys.modules:
    config_stub = types.ModuleType("config")
    config_stub.DB_HOST = ""
    config_stub.DB_NAME = ""
    config_stub.DB_PASSWORD = ""
    config_stub.DB_PATH = "/tmp/olt-man-delta4d5e-c-test.sqlite"
    config_stub.DB_PORT = 3306
    config_stub.DB_TYPE = "sqlite"
    config_stub.DB_USER = ""
    config_stub.DEFAULT_SETTINGS = {}
    config_stub.SETTINGS_FILE = "/tmp/olt-man-delta4d5e-c-settings.json"
    config_stub.USERS_FILE = "/tmp/olt-man-delta4d5e-c-users.json"
    sys.modules["config"] = config_stub
if "telnetlib3" not in sys.modules:
    telnet_stub = types.ModuleType("telnetlib3")
    telnet_stub.open_connection = AsyncMock()
    sys.modules["telnetlib3"] = telnet_stub
if "werkzeug" not in sys.modules:
    werkzeug_stub = types.ModuleType("werkzeug")
    security_stub = types.ModuleType("werkzeug.security")
    security_stub.generate_password_hash = lambda value, *a, **k: "test-hash"
    security_stub.check_password_hash = lambda hashed, value: True
    werkzeug_stub.security = security_stub
    sys.modules["werkzeug"] = werkzeug_stub
    sys.modules["werkzeug.security"] = security_stub

from olt_service_ownership import incident_background_owner_allowed


class IncidentWorkerOwnershipTests(unittest.TestCase):
    def test_worker_owner_is_flask_in_legacy_mode(self):
        self.assertTrue(incident_background_owner_allowed({
            "OLT_CONNECTION_OWNER": "flask", "OLT_CONNECTION_PROCESS": "flask"
        }))
        self.assertFalse(incident_background_owner_allowed({
            "OLT_CONNECTION_OWNER": "flask", "OLT_CONNECTION_PROCESS": "service"
        }))

    def test_worker_owner_is_service_when_service_owns_connections(self):
        self.assertTrue(incident_background_owner_allowed({
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "service"
        }))
        self.assertFalse(incident_background_owner_allowed({
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "flask"
        }))

    def test_start_background_does_not_spawn_in_non_owner_process(self):
        import incidents
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "flask"
        }, clear=False), patch.object(incidents.threading, "Thread") as thread:
            self.assertFalse(incidents.start_background())
        thread.assert_not_called()

    def test_worker_has_cooperative_stop_and_join(self):
        import incidents
        fake_thread = Mock()
        fake_thread.is_alive.return_value = False
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "service"
        }, clear=False), patch.object(incidents.threading, "Thread", return_value=fake_thread):
            # Avoid duplicate global state from another test/process.
            incidents._bg_thread = None
            incidents._bg_started = False
            self.assertTrue(incidents.start_background())
            fake_thread.start.assert_called_once()
            self.assertTrue(incidents.stop_background(timeout=0.1))
            fake_thread.join.assert_called_once()


class RcaReachabilityTests(unittest.TestCase):
    def test_service_owner_routes_switch_probe_through_rpc(self):
        import incident_rca
        adapter = Mock()
        adapter.incidents_host_alive.return_value = {"host": "192.0.2.10", "alive": True}
        with patch("olt_service_ownership.flask_owns_olt_connections", return_value=False), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter", return_value=adapter), \
             patch("incidents.host_alive") as local_probe:
            incident_rca._alive_cache.clear()
            self.assertTrue(incident_rca._alive("192.0.2.10"))
        adapter.incidents_host_alive.assert_called_once_with("192.0.2.10")
        local_probe.assert_not_called()

    def test_rpc_failure_means_unknown_not_down(self):
        import incident_rca
        adapter = Mock()
        adapter.incidents_host_alive.side_effect = OSError("rpc down")
        with patch("olt_service_ownership.flask_owns_olt_connections", return_value=False), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter", return_value=adapter):
            incident_rca._alive_cache.clear()
            self.assertIsNone(incident_rca._alive("192.0.2.11"))


class IncidentHostRpcTests(unittest.IsolatedAsyncioTestCase):
    async def test_host_probe_is_allowlisted_to_olt_and_switch_hosts(self):
        import olt_rpc_incidents
        db_stub = types.ModuleType("db")
        db_stub.load_settings = lambda: {
            "olts": [{"name": "OLT-A", "host": "192.0.2.1"}],
            "incidents": {"topology": {"switches": {
                "SW-A": {"ip": "192.0.2.2"}
            }}}
        }
        with patch.dict(sys.modules, {"db": db_stub}), \
             patch.object(olt_rpc_incidents, "_host_alive", return_value=True) as probe:
            self.assertTrue((await olt_rpc_incidents.host_alive({
                "host": "192.0.2.2", "timeout": 1.0
            }))["alive"])
            with self.assertRaises(ValueError):
                await olt_rpc_incidents.host_alive({"host": "198.51.100.99"})
        probe.assert_called_once_with("192.0.2.2", 1.0)

    async def test_invalid_host_or_timeout_is_rejected(self):
        import olt_rpc_incidents
        with self.assertRaises(ValueError):
            await olt_rpc_incidents.host_alive({"host": "bad;host"})
        with self.assertRaises(ValueError):
            await olt_rpc_incidents.host_alive({"host": "192.0.2.1", "timeout": True})


class HealthProbeOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_bras_probe_remains_available_in_service_owner_flask(self):
        import connection_manager
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "flask"
        }, clear=False), patch.object(connection_manager.asyncio, "open_connection",
                                      new=AsyncMock(return_value=(None, Mock()))) as open_conn:
            result = await connection_manager._probe_tcp(
                "192.0.2.20", resource_kind="bras")
        self.assertIsNone(result)
        open_conn.assert_awaited_once()

    async def test_olt_probe_remains_blocked_in_service_owner_flask(self):
        import connection_manager
        from olt_service_ownership import OltOwnershipError
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "flask"
        }, clear=False), patch.object(connection_manager.asyncio, "open_connection",
                                      new=AsyncMock()) as open_conn:
            with self.assertRaises(OltOwnershipError):
                await connection_manager._probe_tcp("192.0.2.1")
        open_conn.assert_not_awaited()

    async def test_health_probe_selects_bras_kind_only_for_bras_targets(self):
        import connection_manager
        manager = connection_manager.ConnectionManager.__new__(
            connection_manager.ConnectionManager)
        manager._olt_pools = {}
        manager._pool_locks = {}
        probe = AsyncMock(return_value=None)
        with patch.object(connection_manager, "_probe_tcp", new=probe):
            await manager._health_probe("192.0.2.20", [{"kind": "bras"}])
            probe.assert_awaited_with("192.0.2.20", resource_kind="bras")
            probe.reset_mock()
            await manager._health_probe("192.0.2.1", [{"kind": "olt"}])
            probe.assert_awaited_with("192.0.2.1", resource_kind="olt")
            probe.reset_mock()
            await manager._health_probe("192.0.2.30", [
                {"kind": "bras"}, {"kind": "olt"}
            ])
            probe.assert_awaited_with("192.0.2.30", resource_kind="olt")


class ServiceWiringTests(unittest.TestCase):
    def test_incident_host_rpc_is_registered_and_allowlisted(self):
        from olt_connection_service import build_handlers
        from olt_rpc_server import ALLOWED_METHODS
        handlers = build_handlers(types.SimpleNamespace())
        self.assertIn("incidents.host_alive", handlers)
        self.assertIn("incidents.host_alive", ALLOWED_METHODS)

    def test_service_starts_and_stops_incident_worker(self):
        source = (ROOT / "olt_connection_service.py").read_text()
        self.assertIn("start_incident_background", source)
        self.assertIn("stop_incident_background", source)
        self.assertLess(source.index("start_incident_background"),
                        source.index("start_service_monitors"))


if __name__ == "__main__":
    unittest.main()
