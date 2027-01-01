"""Read-only REST API for saved signal measurements and active incidents."""
import unittest
from unittest.mock import patch

from flask import Flask

import incidents
from db import db_conn, execute, executemany
from olt_service import signal_monitor as sm
from routes.api_v1 import api_v1
from routes.signals import signals_bp
from tests.test_signal_monitor import _temp_sqlite_db


class MonitoringApiTests(unittest.TestCase):
    def setUp(self):
        _temp_sqlite_db(self)
        incidents.ensure_tables()
        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(api_v1)
        app.register_blueprint(signals_bp)
        self.client = app.test_client()
        self.headers = {'X-API-Key': 'read'}
        self.enterContext(patch('routes.api_v1.load_settings', return_value={
            'api_keys': [{'key': 'read', 'role': 'user'}, {'key': 'limited', 'role': 'installer'}],
        }))

    def test_auth_and_validation(self):
        for path, invalid in (
            ('/api/v1/signals/history', ['', 'olt=OLT1', 'onu_iface=gpon-onu_1/1/1:1',
                                         'olt=OLT1&onu_iface=bad', 'sn=ABCD&olt=OLT1',
                                         'sn=ABCD&days=-1', 'sn=ABCD&days=366', 'sn=ABCD&days=x']),
            ('/api/v1/incidents/by_login', ['', 'login=%20', 'login=' + 'a' * 129]),
        ):
            self.assertEqual(self.client.get(path).status_code, 401)
            self.assertEqual(self.client.get(path, headers={'X-API-Key': 'limited'}).status_code, 403)
            for query in invalid:
                with self.subTest(path=path, query=query):
                    response = self.client.get(path + '?' + query, headers=self.headers)
                    self.assertEqual(response.status_code, 400)
                    self.assertFalse(response.json['ok'])

    def test_signal_history_by_sn_and_c620_interface(self):
        path = '/api/v1/signals/history'
        cfg = sm.normalize_signal_monitor_settings({})
        for i, sn in enumerate(('SN_A', 'SN_B')):
            sm.ingest_olt_snapshot('OLT-1', '192.0.2.1', {'onus': [{
                'port': 'gpon-olt_1/1/1', 'onu_iface': 'gpon-onu_1/1/1:5', 'sn': sn,
                'is_online': True, 'dn_atten': 22.25, 'up_atten': 24.0, 'onu_rx': -16.5,
            }]}, cfg, now_ts=1_700_000_000 + i * 7200, notify=False)
        settings = {'olts': [{'name': 'OLT-1', 'aliases': ['Alias']}]}
        with patch('routes.signals.load_settings', return_value=settings):
            response = self.client.get(path + '?olt=alias&onu_iface=gpon_onu-1/1/1:5&days=0',
                                       headers=self.headers)
        self.assertTrue(response.json['ok'])
        history = response.json['data']
        self.assertEqual(history['sn_changes'][0]['old_sn'], 'SN_A')
        self.assertEqual(history['current']['onu_iface'], 'gpon-onu_1/1/1:5')
        by_sn = self.client.get(path + '?sn=sn_a&days=0', headers=self.headers).json['data']
        point, = by_sn['points']
        self.assertEqual((point['sn'], point['dn_atten'], point['onu_rx']), ('SN_A', 22.25, -16.5))
        with patch('routes.signals.time.time', return_value=1_710_000_000):
            recent = self.client.get(path + '?sn=SN_A', headers=self.headers).json['data']
        self.assertEqual((recent['days'], recent['points']), (30, []))
        with self.client.session_transaction() as session:
            session['user'] = 'admin'
        ui = self.client.get('/api/signals/history?olt=OLT-1&onu_iface=gpon-onu_1/1/1:5&days=0')
        self.assertEqual(history, ui.json)

    def test_exact_login_across_merged_incidents_and_recovery(self):
        def check(login):
            response = self.client.get('/api/v1/incidents/by_login', query_string={'login': login},
                                       headers=self.headers)
            self.assertTrue(response.json['ok'])
            return response.json['data']

        with db_conn() as c:
            executemany(c, """INSERT INTO incidents
                (id,dedup_key,olt,status,parent_id,started_at,last_signal_at)
                VALUES (?, 'test', 'OLT1', ?, ?, '2026-03-01 10:00:00', '2026-03-01 10:01:00')""",
                        [(1, 'partial', 0), (2, 'merged', 1), (3, 'closed', 0), (4, 'active', 0)])
            executemany(c, """INSERT INTO incident_sessions (incident_id,skey,login,recovered)
                              VALUES (?, 'key', 'Аб_%+1', ?)""", [(1, 1), (2, 0), (3, 0), (4, 1)])
        login = 'АБ_%+1'
        self.assertEqual(check(login), {'login': login, 'in_incident': True, 'pending': True,
                                       'incident_ids': [4, 1]})
        self.assertFalse(check('Аб_%')['in_incident'])
        with db_conn() as c:
            execute(c, 'UPDATE incident_sessions SET recovered=1 WHERE incident_id=2')
        restored = check(login)
        self.assertTrue(restored['in_incident'])
        self.assertFalse(restored['pending'])
        with db_conn() as c:
            execute(c, "UPDATE incidents SET status='closed' WHERE parent_id=0")
        self.assertEqual(check(login), {'login': login, 'in_incident': False, 'pending': False,
                                       'incident_ids': []})
