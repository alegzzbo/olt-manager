import tests  # noqa: F401  (герметичная среда: tests/__init__.py)

from contextlib import contextmanager
import os
import sqlite3
import unittest
from unittest.mock import patch

from flask import Flask

import routes.oxidized as oxd_mod


class OxidizedSearchTests(unittest.TestCase):
    """Tests for capped, LIKE-escaped, and race-safe Oxidized SN search."""

    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            '''
            CREATE TABLE oxidized_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                olt_name TEXT NOT NULL,
                olt_ip TEXT,
                onu_iface TEXT NOT NULL,
                sn TEXT NOT NULL,
                onu_type TEXT,
                updated_at TEXT
            )
            '''
        )
        rows = [
            ('olt-1', '192.0.2.1', 'gpon-onu_1/1/1:1', 'ZTEGC0000001', 'ZTE-F660', '2026-12-16 12:00:00'),
            ('olt-1', '192.0.2.1', 'gpon-onu_1/1/1:2', 'ZTEGC0000002', 'ZTE-F660', '2026-12-16 12:00:00'),
            ('olt-1', '192.0.2.1', 'gpon-onu_1/1/1:3', 'ZTEGC1025A2C', 'ZTE-F660', '2026-12-16 12:00:00'),
            ('olt-2', '',          'gpon-onu_1/1/2:1', 'ZTEGC0000004', 'ZTE-F660', '2026-12-16 12:00:00'),
            ('olt-2', '',          'gpon-onu_1/1/2:2', 'ZTEGC0000005', 'ZTE-F660', '2026-12-16 12:00:00'),
            ('olt-1', '192.0.2.1', 'gpon-onu_1/1/3:1', 'ABCD_1234',    'ZTE-F660', '2026-12-16 12:00:00'),
            ('olt-1', '192.0.2.1', 'gpon-onu_1/1/3:2', 'ABCDX1234',    'ZTE-F660', '2026-12-16 12:00:00'),
            ('olt-1', '192.0.2.1', 'gpon-onu_1/1/3:3', 'ABCD%9999',    'ZTE-F660', '2026-12-16 12:00:00'),
        ]
        self.conn.executemany(
            'INSERT INTO oxidized_cache (olt_name, olt_ip, onu_iface, sn, onu_type, updated_at) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            rows,
        )
        self.conn.commit()

        app = Flask(__name__)
        app.secret_key = 'test-secret'
        app.register_blueprint(oxd_mod.oxidized_bp)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess['user'] = 'operator'
            sess['role'] = 'operator'

        self.settings = {
            'olts': [
                {'name': 'OLT-1', 'host': '192.0.2.1', 'aliases': ['olt-1']},
                {'name': 'OLT-2', 'host': '192.0.2.2', 'aliases': ['olt-2']},
            ]
        }

    def tearDown(self):
        self.conn.close()

    @contextmanager
    def _mock_db(self):
        yield self.conn

    def test_search_requires_min_4_chars(self):
        with patch.object(oxd_mod, 'db_conn', self._mock_db), \
             patch.object(oxd_mod, 'load_settings', return_value=self.settings):
            r = self.client.get('/api/oxidized/search?q=ZTE')
        self.assertEqual(r.status_code, 400)

    def test_search_truncates_with_exact_total_and_caches_olt_lookup(self):
        with patch.object(oxd_mod, 'db_conn', self._mock_db), \
             patch.object(oxd_mod, 'load_settings', return_value=self.settings), \
             patch.object(oxd_mod, '_find_olt', wraps=oxd_mod._find_olt) as spy_find:
            r = self.client.get('/api/oxidized/search?q=ZTEG&limit=3')

        self.assertEqual(r.status_code, 200)
        data = r.json
        self.assertEqual(data['query'], 'ZTEG')
        self.assertEqual(data['limit'], 3)
        self.assertEqual(len(data['results']), 3)
        self.assertEqual(data['total'], 5)
        self.assertTrue(data['truncated'])
        self.assertEqual(data['results'][0]['canonical_name'], 'OLT-1')
        # All 3 rows belong to olt-1 -> cached to a single _find_olt call
        self.assertEqual(spy_find.call_count, 1)

    def test_search_specific_sn_is_not_truncated(self):
        with patch.object(oxd_mod, 'db_conn', self._mock_db), \
             patch.object(oxd_mod, 'load_settings', return_value=self.settings):
            r = self.client.get('/api/oxidized/search?q=ZTEGC1025')
        self.assertEqual(r.status_code, 200)
        data = r.json
        self.assertEqual(data['total'], 1)
        self.assertEqual(len(data['results']), 1)
        self.assertFalse(data['truncated'])
        self.assertEqual(data['results'][0]['sn'], 'ZTEGC1025A2C')

    def test_search_escapes_sql_wildcards(self):
        with patch.object(oxd_mod, 'db_conn', self._mock_db), \
             patch.object(oxd_mod, 'load_settings', return_value=self.settings):
            r_all_under = self.client.get('/api/oxidized/search?q=____')
            r_under = self.client.get('/api/oxidized/search?q=ABCD_')
            r_pct = self.client.get('/api/oxidized/search?q=ABCD%25')
        self.assertEqual(r_all_under.json['total'], 0)
        self.assertEqual([x['sn'] for x in r_under.json['results']], ['ABCD_1234'])
        self.assertEqual([x['sn'] for x in r_pct.json['results']], ['ABCD%9999'])

    def test_limit_is_clamped_safely(self):
        self.assertEqual(oxd_mod._parse_search_limit(None), 200)
        self.assertEqual(oxd_mod._parse_search_limit('bad'), 200)
        self.assertEqual(oxd_mod._parse_search_limit('0'), 1)
        self.assertEqual(oxd_mod._parse_search_limit('-5'), 1)
        self.assertEqual(oxd_mod._parse_search_limit('99999'), 500)

    def test_frontend_uses_abortable_search_and_truncation_banner(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'templates', 'index.html'), encoding='utf-8') as f:
            html = f.read()
        with open(os.path.join(root, 'static', 'js', 'main.js'), encoding='utf-8') as f:
            js = f.read()
        self.assertIn('id="oxd-search-meta"', html)
        self.assertIn('AbortController', js)
        self.assertIn('_oxdCancelSearch()', js)
        self.assertIn('d.truncated', js)
