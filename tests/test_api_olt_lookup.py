import tests  # noqa: F401  (герметичная среда: tests/__init__.py)
import importlib.machinery
import importlib.util
import os
import sys
import unittest
from unittest.mock import patch

if 'config' not in sys.modules:
    try:
        import config  # noqa: F401
    except ModuleNotFoundError:
        _cfg_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'config.py.example')
        _loader = importlib.machinery.SourceFileLoader('config', _cfg_path)
        _spec = importlib.util.spec_from_loader('config', _loader)
        _mod = importlib.util.module_from_spec(_spec)
        _loader.exec_module(_mod)
        sys.modules['config'] = _mod

from flask import Flask
from routes.api_v1 import api_v1


class OltLookupTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.olts = [
            {'name': 'v4', 'host': '192.0.2.10', 'password': 'private'},
            {'name': 'v6', 'host': '2001:0db8:0:0:0:0:0:1'},
            {'name': 'dns', 'host': 'host.example'},
        ]

    def lookup(self, query, role='user'):
        with patch('routes.api_v1.load_settings', return_value={
            'api_keys': [{'key': 'test', 'role': role}], 'olts': self.olts,
        }):
            return self.client.get('/api/v1/olt/lookup' + query, headers={'X-API-Key': 'test'})

    def test_lookup(self):
        for address, name in [('192.0.2.10', 'v4'), ('2001:db8::1', 'v6')]:
            response = self.lookup('?ip=' + address)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json, {'ok': True, 'data': {'olt': name, 'ip': address}})

    def test_invalid_missing_and_duplicate(self):
        for query in ['', '?ip=', '?ip=host.example', '?ip=192.0.2.10/32', '?ip=::1&ip=::2']:
            self.assertEqual(self.lookup(query).status_code, 400)
        self.assertEqual(self.lookup('?ip=192.0.2.11').status_code, 404)
        self.olts.append({'name': 'another', 'host': '192.0.2.10'})
        self.assertEqual(self.lookup('?ip=192.0.2.10').status_code, 409)

    def test_auth_and_installer_forbidden(self):
        self.assertEqual(self.client.get('/api/v1/olt/lookup?ip=::1').status_code, 401)
        self.assertEqual(self.lookup('?ip=192.0.2.10', role='installer').status_code, 403)


if __name__ == '__main__':
    unittest.main()
