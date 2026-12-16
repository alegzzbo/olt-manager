import tests  # noqa: F401  (герметичная среда: tests/__init__.py)

import os
import re
import unittest
from unittest.mock import patch

import incident_vlogs as vl
import incidents
from db import db_conn, execute, fetchone, init_db


_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class IncidentVlogsAndCloseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        incidents.ensure_tables()

    def setUp(self):
        with db_conn() as c:
            execute(c, 'DELETE FROM incident_alerts')
            execute(c, 'DELETE FROM incident_sessions')
            execute(c, 'DELETE FROM incident_logs')
            execute(c, 'DELETE FROM incidents')

    def test_radius_query_uses_victorialogs_schema_and_parses_sessions(self):
        cfg = dict(incidents.DEFAULTS)
        cfg.update({'vlogs_url': 'https://logs.svc.ccs.ru', 'vlogs_user': 'oltman', 'vlogs_password': 'pw'})
        q_port = vl.radius_query(cfg, ['OLT_Pokrov', 'olt-pokrov'], 'gpon-olt_1/2/7', 'Stop')
        self.assertIn('log_source:radius_accounting circuit_node:*', q_port)
        self.assertIn('"status":="Stop"', q_port)
        self.assertIn('"circuit_node":~"(?i)^(OLT_Pokrov|olt\\\\-pokrov)$"', q_port)
        self.assertIn('"circuit_port":in("1/2/7","gpon-olt_1/2/7")', q_port)

        q_olt = vl.radius_query(cfg, ['OLT_Fedotovo'], '', 'Start')
        self.assertIn('"status":="Start"', q_olt)
        self.assertNotIn('circuit_port', q_olt)

        rec = {
            '_time': '2026-12-16T12:30:05.123456Z',
            'log_source': 'radius_accounting',
            'status': 'Stop',
            'circuit_node': 'OLT_Pokrov',
            'circuit_port': '1/2/7',
            'circuit_llid': '12',
            'radius_user': 'pppoe_user_1',
            'client_mac': 'AA:BB:CC:DD:EE:FF',
        }
        sess = vl.parse_session(cfg, rec)
        self.assertIsNotNone(sess)
        self.assertEqual(sess['login'], 'pppoe_user_1')
        self.assertEqual(sess['mac'], 'aa:bb:cc:dd:ee:ff')
        self.assertEqual(sess['port'], 'gpon-olt_1/2/7')
        self.assertEqual(sess['onu'], 'gpon-onu_1/2/7:12')

    def test_legacy_circuit_id_mode_and_settings_normalization(self):
        # Untouched legacy DB defaults auto-upgrade to new VictoriaLogs schema
        untouched = dict(incidents._LEGACY_VL_DEFAULTS, vlogs_url='https://logs.svc.ccs.ru')
        with patch('incidents.load_settings', return_value={'incidents': untouched}):
            c = incidents.cfg()
        self.assertEqual(c['vl_f_login'], 'radius_user')
        self.assertEqual(c['vl_f_node'], 'circuit_node')
        self.assertIn('log_source:radius_accounting', c['vl_radius_filter'])

        # Customized legacy setup preserves regex Agent-Circuit-Id mode
        custom_legacy = dict(incidents._LEGACY_VL_DEFAULTS, vl_f_login='CustomUser', vl_f_circuit='Custom-CID')
        with patch('incidents.load_settings', return_value={'incidents': custom_legacy}):
            c2 = incidents.cfg()
        self.assertEqual(c2['vl_f_login'], 'CustomUser')
        self.assertEqual(c2['vl_f_node'], '')
        q_leg = vl.radius_query(c2, ['OLT1'], 'gpon-olt_1/5/3', 'Stop')
        self.assertIn('"Custom-CID":~', q_leg)

    def test_auto_enrichment_populates_logins_and_recovery_from_vlogs(self):
        cfg = dict(incidents.DEFAULTS, vlogs_url='https://logs.svc.ccs.ru', vlogs_user='oltman',
                   vlogs_password='pw', notify_delay_sec=0)
        with patch('incidents.cfg', return_value=cfg), \
             patch('incidents.threading.Thread'):
            res = incidents.process_webhook({
                'alerts': [{
                    'status': 'firing',
                    'labels': {
                        'alertname': 'RadiusMassDisconnects',
                        'severity': 'warning',
                        'instance': 'OLT_Pokrov-1/2/7',
                        'service': 'radius',
                        'timeout': '172800',
                        'description': 'За 90 секунд: 2 уникальных абонентов.',
                    },
                    'annotations': {},
                    'fingerprint': 'fp-vl-1',
                }]
            })
        iid = res['created'][0]

        stop_rows = [
            {'_time': '2026-12-16T12:00:01Z', 'circuit_node': 'OLT_Pokrov', 'circuit_port': '1/2/7',
             'circuit_llid': '5', 'radius_user': 'sub_alpha', 'client_mac': '00:11:22:33:44:55'},
            {'_time': '2026-12-16T12:00:02Z', 'circuit_node': 'OLT_Pokrov', 'circuit_port': '1/2/7',
             'circuit_llid': '8', 'radius_user': 'sub_beta', 'client_mac': '00:11:22:33:44:66'},
        ]
        log_rows = [
            {'_time': '2026-12-16T12:00:00Z', 'host': '10.21.108.2', 'olt': 'OLT_Pokrov',
             'gpon_status': 'alarm', 'gpon_port': '1/2/7', 'gpon_key': 'ZTEG1'},
        ]

        def fake_run_query(_cfg, query, _start, _end, limit=5000):
            if '"status":="Stop"' in query:
                return stop_rows
            if '"status":="Start"' in query:
                return [stop_rows[0] | {'_time': '2026-12-16T12:05:00Z', 'status': 'Start'}]
            return log_rows

        with patch('incidents.cfg', return_value=cfg), \
             patch('incidents.load_settings', return_value={'olts': [{'name': 'OLT_Pokrov', 'host': '10.21.108.2', 'vendor': 'zte'}]}), \
             patch('incidents.host_alive', return_value=True), \
             patch('incident_vlogs.run_query', side_effect=fake_run_query):
            incidents.enrich(iid, force=True)
            incidents.check_recovery(iid)

        detail = incidents.get_incident(iid)
        self.assertEqual(detail['sessions_total'], 2)
        self.assertEqual(detail['sessions_recovered'], 1)
        self.assertEqual(detail['status'], 'partial')
        self.assertEqual([s['login'] for s in detail['sessions']], ['sub_beta', 'sub_alpha'])
        self.assertEqual(detail['logs'][0]['host'], '10.21.108.2')

    def test_manual_close_persists_reason_and_ui_renders_it(self):
        cfg = dict(incidents.DEFAULTS)
        with patch('incidents.cfg', return_value=cfg), \
             patch('incidents.threading.Thread'):
            res = incidents.process_webhook({
                'alerts': [{
                    'status': 'firing',
                    'labels': {'alertname': 'RadiusMassDisconnectsOlt', 'severity': 'critical', 'instance': 'OLT1'},
                    'annotations': {},
                    'fingerprint': 'fp-close',
                }]
            })
        iid = res['created'][0]
        self.assertTrue(incidents.close_incident(iid, 'alegzz', '  ложный алерт  '))

        arch = incidents.list_incidents(archive=True)
        self.assertEqual(arch[0]['close_reason'], 'ложный алерт')
        self.assertEqual(arch[0]['closed_by'], 'alegzz')

        detail = incidents.get_incident(iid)
        self.assertEqual(detail['close_reason'], 'ложный алерт')
        self.assertEqual(detail['closed_by'], 'alegzz')

        with open(os.path.join(_ROOT, 'static', 'js', 'main.js'), encoding='utf-8') as f:
            js = f.read()
        self.assertIn('Причина закрытия', js)
        self.assertIn('closeCell', js)
        self.assertIn('i.close_reason', js)
        self.assertRegex(js, re.compile(r'i\.close_reason.*i\.closed_by'))
        self.assertIn('id="inc-sess-filter"', js)
        self.assertIn('_incRenderSessions()', js)
        self.assertIn('_incScheduleLoad(', js)
        self.assertIn('function _brasLink(', js)
        self.assertIn('addrGoToBras(', js)
        self.assertIn('?module=bras&q=', js)

    def test_authenticated_api_rate_limit_allows_bursts_beyond_anon_quota(self):
        import app as appmod
        with patch.dict(os.environ, {}, clear=False), \
             patch('app._do_background_init'), patch('app.threading.Thread'):
            flask_app = appmod.create_app()
        with appmod._api_rl_lock:
            appmod._api_rl.clear()

        client = flask_app.test_client()
        # Unauthenticated hits 429 at 60 requests
        anon_codes = [client.get('/api/version', environ_base={'REMOTE_ADDR': '198.51.100.10'}).status_code
                      for _ in range(65)]
        self.assertIn(429, anon_codes)

        # Authenticated session enjoys higher per-(user, ip) quota (240 req/min)
        with patch('auth.load_users', return_value={'adm': {'role': 'admin', 'password': '', 'prefs': {}}}):
            with client.session_transaction() as sess:
                sess['user'] = 'adm'
                sess['role'] = 'admin'
            auth_codes = [client.get('/api/version', environ_base={'REMOTE_ADDR': '198.51.100.11'}).status_code
                          for _ in range(80)]
        self.assertNotIn(429, auth_codes)
