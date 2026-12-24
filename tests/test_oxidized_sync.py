import tests  # noqa: F401

import sqlite3
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from flask import Flask

import db
from routes import oxidized as oxd


class OxidizedSyncTests(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript(db._SCHEMA_SQLITE)
        self.conn = conn
        self.node = dict(name='site-1', ip='192.0.2.1', model='ZTEOLT620', mtime='v1')
        self.cfg = dict(url='https://oxd.example', auto_add_olts=True, auto_update_ip=True)
        self.settings = dict(oxidized=self.cfg, olts=[])
        self.nodes = Mock()
        self.nodes.json.return_value = [self.node]
        self.config = Mock(text='\ufeff  hostname "OLT_Site"\r\ninterface gpon_olt-1/2/13\n onu 1 sn ZTEG12345678\n')
        self.enterContext(patch('db.db_type', return_value='sqlite'))
        self.enterContext(patch.object(oxd, 'db_conn', return_value=conn))
        self.enterContext(patch.object(oxd, 'load_settings', return_value=self.settings))
        self.enterContext(patch.object(oxd, 'settings_write_lock', return_value=nullcontext()))
        self.enterContext(patch.object(oxd, 'invalidate_settings_cache'))
        self.enterContext(patch.object(oxd, 'flask_owns_olt_connections', return_value=True))
        self.save = self.enterContext(patch.object(oxd, 'save_setting_key'))
        self.acquire = self.enterContext(patch('cluster_state.try_dist_lock', return_value=(True, 'token')))
        self.release = self.enterContext(patch('cluster_state.release_dist_lock'))
        self.get = self.enterContext(patch('requests.get', side_effect=[self.nodes, self.config]))

    def test_manual_sync_populates_hostname_before_background_skips_unchanged_config(self):
        with Flask(__name__).app_context(), patch.object(oxd, '_oxidized_get', side_effect=[self.nodes, self.config]):
            result = oxd._run_manual_sync(self.cfg['url'], {'ZTEOLT620'}, False)
            self.assertEqual(result.get_json()['updated'], 1)
        self.save.assert_not_called()
        oxd._do_sync()
        self.get.assert_called_once()
        self.release.assert_called_once_with('oxidized_autosync', 'token')
        olt, = self.save.call_args.args[1]
        self.assertEqual((olt['name'], olt['aliases']), ('OLT_Site', ['site-1']))
        self.assertEqual(self.conn.execute('SELECT onu_iface FROM oxidized_cache').fetchone()[0],
                         'gpon-onu_1/2/13:1')

    def test_missing_hostname_recovers_even_with_old_marker_and_preserves_settings(self):
        self.conn.execute("INSERT INTO oxidized_sync VALUES ('site-1', 'v1', '2026-01-01')")
        self.settings['olts'] = [dict(name='site-1', host='192.0.2.1', aliases=['old'], vendor='C620')]
        oxd._do_sync()
        self.assertEqual(self.get.call_count, 2)
        self.save.assert_called_once_with('olts', [dict(name='OLT_Site', host='192.0.2.1',
                                                       aliases=['old', 'site-1'], vendor='C620')])

    def test_missing_hostname_with_hash_and_custom_name(self):
        self.node['mtime'] = 'unknown'
        self.conn.execute("INSERT INTO oxidized_sync VALUES ('site-1', ?, '2026-01-01')",
                          (oxd._get_marker(self.config.text),))
        self.conn.execute("INSERT INTO oxidized_node_names VALUES ('site-1', '', '192.0.2.1', '2026-01-01')")
        self.settings['olts'] = [dict(name='Custom', host='192.0.2.1')]
        oxd._do_sync()
        self.assertEqual(self.conn.execute('SELECT hostname FROM oxidized_node_names').fetchone()[0], 'OLT_Site')
        self.save.assert_called_once_with('olts', [dict(name='Custom', host='192.0.2.1', aliases=['site-1'])])

    def test_hostname_conflict_does_not_change_either_olt(self):
        self.settings['olts'] = [dict(name='site-1', host='192.0.2.1'), dict(name='OLT_Site', host='192.0.2.2')]
        with self.assertLogs(oxd.log, 'WARNING') as logs:
            oxd._do_sync()
        self.assertIn('conflicting OLT matches', logs.output[0])
        self.save.assert_not_called()

    def test_no_automatic_rename_when_auto_add_disabled(self):
        self.cfg['auto_add_olts'] = False
        self.settings['olts'] = [dict(name='site-1', host='192.0.2.1')]
        oxd._do_sync()
        self.save.assert_not_called()

    def test_release_on_failure_and_early_return_only_when_acquired(self):
        self.get.side_effect = TimeoutError('offline')
        with self.assertLogs(oxd.log, 'WARNING'):
            oxd._do_sync()
        self.release.assert_called_once_with('oxidized_autosync', 'token')
        self.release.reset_mock()
        self.cfg['url'] = ''
        oxd._do_sync()
        self.release.assert_called_once_with('oxidized_autosync', 'token')
        self.release.reset_mock()
        self.acquire.return_value = (False, None)
        oxd._do_sync()
        self.release.assert_not_called()
