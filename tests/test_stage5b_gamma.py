import unittest
from unittest.mock import patch

from olt_service_config import ConfigUnavailable, load_olt_inventory
from olt_connection_service import build_handlers


class Stage5BGammaTests(unittest.IsolatedAsyncioTestCase):
    def test_inventory_is_safe_and_deduplicated(self):
        settings = {
            "olt_pool_size": 2,
            "olts": [
                {"name": "OLT-A", "host": "10.0.0.1", "vendor": "zte", "username": "admin", "password": "secret"},
                {"name": "OLT-A-alias", "host": "10.0.0.1", "vendor": "zte", "password": "secret2"},
                {"name": "OLT-B", "host": "10.0.0.2", "vendor": "bdcom", "pool_size": 4},
            ],
            "olt_credentials": {"password": "global-secret"},
        }
        result = load_olt_inventory(lambda: settings)
        self.assertEqual(result["count"], 2)
        self.assertEqual([x["host"] for x in result["olts"]], ["10.0.0.1", "10.0.0.2"])
        self.assertEqual(result["olts"][0]["pool_size"], 2)
        self.assertNotIn("password", str(result))
        self.assertNotIn("username", str(result))
        self.assertEqual(len(result["revision"]), 64)

    def test_database_failure_does_not_return_empty_inventory(self):
        with patch("olt_service_config._read_authoritative_settings", side_effect=ConfigUnavailable("db down")):
            with self.assertRaises(ConfigUnavailable):
                load_olt_inventory()

    async def test_rpc_inventory_endpoint_returns_only_metadata(self):
        state = {"snapshot": {"revision": "a" * 64, "count": 1,
                              "olts": [{"name": "OLT-A", "host": "10.0.0.1",
                                        "vendor": "zte", "pool_size": 2}]}}
        handlers = build_handlers(object(), state)
        result = await handlers["olt.list"]({})
        self.assertEqual(result["state"], "observed")
        self.assertNotIn("password", str(result))


if __name__ == "__main__":
    unittest.main()
