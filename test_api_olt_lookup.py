import unittest
from unittest.mock import patch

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

    def lookup(self, query):
        with patch('routes.api_v1.load_settings', return_value={
            'api_keys': [{'key': 'test', 'role': 'user'}], 'olts': self.olts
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

    def test_anonymous(self):
        self.assertEqual(self.client.get('/api/v1/olt/lookup?ip=::1').status_code, 401)
