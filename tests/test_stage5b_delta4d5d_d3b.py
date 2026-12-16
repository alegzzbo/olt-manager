import asyncio
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from flask import Flask
from routes.settings import settings_bp
from olt_connection_service import build_handlers
from olt_rpc_server import ALLOWED_METHODS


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
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.monitor_reconcile_pools",
                   return_value={"reset": ["192.0.2.1"], "closed": []}) as reconcile, \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.uncfg_configure",
                   return_value={"enabled": True, "interval": 120}) as configure:
            response = self.client.post("/api/settings", json=self.new)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        reconcile.assert_called_once_with()
        configure.assert_called_once_with()

    def test_service_owner_does_not_call_service_when_olt_settings_unchanged(self):
        unchanged = dict(self.old)
        unchanged["oxidized"] = {"auto_sync": False}
        with self._post_patches("service"), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.monitor_reconcile_pools") as reconcile, \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.uncfg_configure") as configure:
            response = self.client.post("/api/settings", json=unchanged)
        self.assertEqual(response.status_code, 200)
        reconcile.assert_not_called()
        configure.assert_not_called()

    def test_service_rpc_failure_reports_saved_settings_and_does_not_touch_local_manager(self):
        with self._post_patches("service"), \
             patch("routes.settings.cm.reset_olt_pool") as reset, \
             patch("routes.settings.cm.close_removed_olt_pools") as close, \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.monitor_reconcile_pools",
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


if __name__ == "__main__":
    unittest.main()
