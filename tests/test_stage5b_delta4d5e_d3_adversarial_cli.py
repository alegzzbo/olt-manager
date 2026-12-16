"""D3 adversarial integration tests: exercise the real policy CLI in isolated repo copies.

No OLT hardware is contacted and the source checkout is never mutated.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PolicyCliAdversarialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "olt-man"
        shutil.copytree(
            ROOT, self.root,
            ignore=shutil.ignore_patterns(
                ".git", "__pycache__", ".pytest_cache", ".venv", "venv",
                "node_modules", "*.pyc", "*.pyo",
            ),
        )

    def run_policy(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = "."
        return subprocess.run(
            [sys.executable, "-S", "-m", "tools.olt_transport_policy", "."],
            cwd=self.root, env=env, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=30,
        )

    def test_clean_checkout_and_bras_only_route_pass_real_cli(self):
        route = self.root / "routes" / "d3_bras_only.py"
        route.write_text(
            "from connection_manager import cm\n"
            "def endpoint():\n"
            "    return cm.bras_status('bras-a')\n",
            encoding="utf-8",
        )
        result = self.run_policy()
        self.assertEqual(result.returncode, 0, result.stdout)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["summary"]["new_route_sites"], 0)

    def test_combined_adversarial_bypasses_fail_real_cli(self):
        route = self.root / "routes" / "d3_adversarial.py"
        route.write_text(
            "from olt_driver import olt_run as direct_run\n"
            "def endpoint(manager):\n"
            "    direct_run('OLT-A', [])\n"
            "    return getattr(manager, 'olt_run')('OLT-A', [])\n",
            encoding="utf-8",
        )

        service = self.root / "olt_connection_service.py"
        source = service.read_text(encoding="utf-8")
        needle = '"health.ping": health_ping,'
        self.assertIn(needle, source)
        service.write_text(
            source.replace(needle, needle + '\n        "d3.unauthorized": health_ping,', 1),
            encoding="utf-8",
        )

        driver = self.root / "olt_driver.py"
        source = driver.read_text(encoding="utf-8")
        guard = "    assert_flask_direct_olt_access_allowed()\n"
        self.assertIn(guard, source)
        driver.write_text(source.replace(guard, "", 1), encoding="utf-8")

        result = self.run_policy()
        self.assertEqual(result.returncode, 1, result.stdout)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertGreater(payload["summary"]["new_route_sites"], 0)
        self.assertGreater(payload["summary"]["reflective_access_sites"], 0)
        self.assertIn("d3.unauthorized", payload["rpc_handlers_missing_allowlist"])
        self.assertTrue(any("olt_run" in e for e in payload["guard_contract_errors"]))

    def test_syntax_error_fails_real_cli(self):
        route = self.root / "routes" / "d3_syntax_error.py"
        route.write_text("def broken(:\n    pass\n", encoding="utf-8")
        result = self.run_policy()
        self.assertEqual(result.returncode, 1, result.stdout)
        payload = json.loads(result.stdout)
        self.assertGreater(payload["summary"]["syntax_errors"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
