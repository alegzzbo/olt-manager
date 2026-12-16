import unittest
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cryptography.fernet import Fernet
from tools.rotate_olt_secrets import (
    parse_env, update_env_text, transform_secrets, verify_new_secrets,
    RotationError, secret_fields,
)


class EnvTests(unittest.TestCase):
    def test_update_preserves_comments_and_unrelated_values(self):
        src = "# comment\nOLT_SECRET=old\nOTHER=value\n"
        out = update_env_text(src, {"OLT_SECRET": "new", "OLT_ENCRYPT_KEY": "key"})
        self.assertIn("# comment", out)
        self.assertIn("OLT_SECRET=new", out)
        self.assertIn("OTHER=value", out)
        self.assertIn("OLT_ENCRYPT_KEY=key", out)

    def test_parse_export_and_quotes(self):
        parsed = parse_env("export A='one'\nB=two\n# C=x\n")
        self.assertEqual(parsed, {"A": "one", "B": "two"})


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.old = Fernet.generate_key()
        self.new = Fernet.generate_key()

    def test_all_supported_fields_are_rotated(self):
        f = Fernet(self.old)
        settings = {
            "olt_credentials": {"password": "enc:" + f.encrypt(b"p1").decode()},
            "olts": [{"password": "enc:" + f.encrypt(b"p2").decode()}],
            "bras": [{"password": "enc:" + f.encrypt(b"p3").decode()}],
            "api_keys": [{"key": "enc:" + f.encrypt(b"k").decode()}],
            "zabbix": {"token": "enc:" + f.encrypt(b"z").decode()},
            "oxidized": {"token": "enc:" + f.encrypt(b"o").decode()},
            "esb": {"token": "enc:" + f.encrypt(b"e").decode()},
            "incidents": {"telegram_token": "enc:" + f.encrypt(b"t").decode()},
            "_secret_key": "enc:" + f.encrypt(b"s").decode(),
        }
        transformed, count = transform_secrets(settings, self.old, self.new)
        self.assertEqual(count, 9)
        self.assertEqual(verify_new_secrets(transformed, self.new), 9)
        with self.assertRaises(Exception):
            verify_new_secrets(transformed, self.old)

    def test_plaintext_is_encrypted(self):
        settings = {"zabbix": {"token": "legacy-plaintext"}}
        transformed, count = transform_secrets(settings, self.old, self.new)
        self.assertEqual(count, 1)
        self.assertTrue(transformed["zabbix"]["token"].startswith("enc:"))

    def test_wrong_old_key_fails_closed(self):
        settings = {"zabbix": {"token": "enc:" + Fernet.generate_key().decode()}}
        # Construct a valid ciphertext under an unrelated key.
        other = Fernet.generate_key()
        settings["zabbix"]["token"] = "enc:" + Fernet(other).encrypt(b"secret").decode()
        with self.assertRaises(RotationError):
            transform_secrets(settings, self.old, self.new)

    def test_input_not_mutated(self):
        settings = {"zabbix": {"token": "plain"}}
        transformed, _ = transform_secrets(settings, self.old, self.new)
        self.assertEqual(settings["zabbix"]["token"], "plain")
        self.assertNotEqual(transformed["zabbix"]["token"], "plain")


if __name__ == "__main__":
    unittest.main()
