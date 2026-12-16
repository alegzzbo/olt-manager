import unittest
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from olt_service_ownership import (
    flask_owns_olt_connections,
    flask_olt_health_enabled,
    flask_olt_rogue_timer_enabled,
    flask_olt_warmup_enabled,
)


class Delta4D5DD3OwnershipTests(unittest.TestCase):
    def test_default_preserves_legacy_flask_ownership(self):
        env = {}
        self.assertTrue(flask_owns_olt_connections(env))
        self.assertTrue(flask_olt_warmup_enabled(env))
        self.assertTrue(flask_olt_health_enabled(env))
        self.assertTrue(flask_olt_rogue_timer_enabled(env))

    def test_service_owner_disables_all_flask_olt_lifecycle_tasks(self):
        env = {
            "OLT_CONNECTION_OWNER": "service",
            "OLT_WARMUP": "1",
            "OLT_HEALTH": "1",
        }
        self.assertFalse(flask_owns_olt_connections(env))
        self.assertFalse(flask_olt_warmup_enabled(env))
        self.assertFalse(flask_olt_health_enabled(env))
        self.assertFalse(flask_olt_rogue_timer_enabled(env))

    def test_explicit_flags_still_disable_flask_tasks(self):
        env = {
            "OLT_CONNECTION_OWNER": "flask",
            "OLT_WARMUP": "0",
            "OLT_HEALTH": "0",
        }
        self.assertTrue(flask_owns_olt_connections(env))
        self.assertFalse(flask_olt_warmup_enabled(env))
        self.assertFalse(flask_olt_health_enabled(env))
        self.assertTrue(flask_olt_rogue_timer_enabled(env))

    def test_owner_value_is_normalized(self):
        self.assertFalse(flask_owns_olt_connections({
            "OLT_CONNECTION_OWNER": " SERVICE "
        }))


if __name__ == "__main__":
    unittest.main()
