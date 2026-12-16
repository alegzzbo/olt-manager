import unittest
from unittest.mock import Mock

from olt_service_monitors import (
    MonitorOwnershipError, build_olt_health_targets, start_service_monitors,
)


class Delta3CTests(unittest.TestCase):
    def test_build_targets_deduplicates_shared_host(self):
        settings = {"olts": [
            {"name": "OLT-A", "host": "10.0.0.1"},
            {"name": "OLT-A-alias", "host": "10.0.0.1"},
            {"name": "OLT-B", "host": "10.0.0.2"},
            {"name": "", "host": "10.0.0.3"},
        ]}
        self.assertEqual(build_olt_health_targets(settings), [
            {"kind": "olt", "name": "OLT-A", "host": "10.0.0.1"},
            {"kind": "olt", "name": "OLT-B", "host": "10.0.0.2"},
        ])

    def test_monitors_are_disabled_by_default(self):
        manager = Mock()
        result = start_service_monitors(manager, settings_loader=lambda: {})
        self.assertFalse(result["enabled"])
        manager.start_health.assert_not_called()
        manager.start_rogue_timer.assert_not_called()

    def test_owner_guard_prevents_dual_connection_owners(self):
        manager = Mock()
        with self.assertRaises(MonitorOwnershipError):
            start_service_monitors(
                manager, settings_loader=lambda: {"olts": []},
                environ={"OLT_ENABLE_SERVICE_MONITORS": "1",
                         "OLT_CONNECTION_OWNER": "flask"},
            )
        manager.start_health.assert_not_called()

    def test_starts_health_and_uncfg_when_service_owns_connections(self):
        manager = Mock()
        settings = {"olts": [
            {"name": "OLT-A", "host": "10.0.0.1"},
            {"name": "OLT-B", "host": "10.0.0.2"},
        ], "rogue_enabled": True, "rogue_check_interval": 120}
        result = start_service_monitors(
            manager, settings_loader=lambda: settings,
            environ={"OLT_ENABLE_SERVICE_MONITORS": "1",
                     "OLT_CONNECTION_OWNER": "service"},
        )
        self.assertTrue(result["enabled"])
        self.assertEqual(result["health_targets"], 2)
        manager.start_health.assert_called_once()
        manager.start_rogue_timer.assert_called_once_with(120)

    def test_uncfg_interval_is_bounded(self):
        manager = Mock()
        settings = {"olts": [], "rogue_enabled": True, "rogue_check_interval": 1}
        start_service_monitors(
            manager, settings_loader=lambda: settings,
            environ={"OLT_ENABLE_SERVICE_MONITORS": "1",
                     "OLT_CONNECTION_OWNER": "service"},
        )
        manager.start_rogue_timer.assert_called_once_with(30)

    def test_invalid_settings_are_rejected(self):
        with self.assertRaises(ValueError):
            build_olt_health_targets({"olts": "not-a-list"})


if __name__ == "__main__":
    unittest.main()
