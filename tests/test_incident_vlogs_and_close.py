import tests  # noqa: F401  (герметичная среда: tests/__init__.py)

import os
import re
import unittest
from unittest.mock import patch

import incident_vlogs as vl
import incidents
from db import db_conn, execute, executemany, fetchone, init_db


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

    def _anchor_radius_events(self, iid, at='2026-12-16T12:00:00Z'):
        # Fixtures use absolute VictoriaLogs timestamps, independent of the test clock.
        origin = vl.to_local(at)
        with db_conn() as c:
            execute(c, 'UPDATE incidents SET started_at=? WHERE id=?', (origin, iid))
        self.enterContext(patch('incidents._now', return_value=incidents._shift(origin, 1800)))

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

    def test_snmp_close_marks_onu_not_session(self):
        with db_conn() as c:
            iid = execute(c, 'INSERT INTO incidents (dedup_key, olt, scope, status, started_at, last_signal_at) '
                             "VALUES ('k','O','port','active','2026-01-01 00:00:00','2026-01-01 00:00:00')")
            sid = execute(c, 'INSERT INTO incident_sessions (incident_id,skey,login,onu) VALUES (?,?,?,?)',
                          (iid, 'u', 'u', 'gpon-onu_1/1/1:1'))
        with patch('incidents._emit_update'), patch('incidents.threading.Thread'):
            self.assertTrue(incidents._mark_recovered(iid, checked_onus={sid: 'gpon-onu_1/1/1:1'}))
        row = incidents.get_incident(iid)
        session = row['sessions'][0]
        self.assertEqual((session['recovered'], session['started_at'], session['onu_up']), (0, '', 1))
        self.assertEqual((row['onu_recovered'], row['sessions_recovered'], row['recovery_pct']), (1, 0, 100))

    def test_onu_only_close_waits_for_stop_catchup(self):
        now = incidents._now()
        with db_conn() as c:
            iid = execute(c, 'INSERT INTO incidents (dedup_key, olt, scope, status, started_at, last_signal_at, '
                             "sessions_total, sessions_restored) VALUES ('k','O','port','active',?,?,1,1)", (now, now))
            execute(c, 'INSERT INTO incident_sessions (incident_id,skey,login,onu_up) VALUES (?,?,?,1)',
                    (iid, 'u', 'u'))
        self.assertFalse(incidents._mark_recovered(iid))

    def test_onu_states_use_rpc_when_service_owns_olt(self):
        env = {'OLT_CONNECTION_OWNER': 'service', 'OLT_CONNECTION_PROCESS': 'flask'}
        with patch.dict('os.environ', env), \
             patch('olt_rpc.adapter.OltReadOnlyRpcAdapter') as adapter, \
             patch('snmp.get_port_states_snmp_sync') as direct:
            incidents._onu_states('O', 'gpon-olt_1/1/1')
        adapter.return_value.incidents_onu_states.assert_called_once_with('O', 'gpon-olt_1/1/1')
        direct.assert_not_called()

    def test_onu_up_counts_only_after_real_drop(self):
        from db import fetchone
        ocfg = {'host': '192.0.2.1', 'community': 'x', 'vendor': 'zte'}
        with db_conn() as c:
            for sn in ('SN1', 'SN2'):
                execute(c, 'INSERT INTO incident_sessions (incident_id,skey,login,sn,port,stopped_at) '
                           'VALUES (?,?,?,?,?,?)', (1, sn, sn, sn, 'gpon-olt_1/1/1', '2026-12-22 10:00:00'))
        states = [{'lead': i, 'sn': f'SN{i}', 'phase': 'working'} for i in (1, 2)]
        with patch('snmp.get_port_states_snmp_sync', return_value=states), \
             patch('olt_driver.get_olt_config', return_value=ocfg), \
             patch('snmp.get_port_offline_info_snmp_sync',
                   return_value={1: {'time': '2026-12-22 10:00:05'}}):
            incidents._check_onu(1, 'O', ocfg)
        with db_conn() as c:
            row = fetchone(c, 'SELECT SUM(onu_up) AS n, MIN(sn) AS s FROM incident_sessions WHERE onu_up=1')
        self.assertEqual((row['n'], row['s']), (1, 'SN1'))

    def test_stop_ids_distinguish_new_session_from_stopped_one(self):
        cfg = dict(incidents.DEFAULTS)
        rec = {'radius_user': 'u1', 'session_id': 'old', 'circuit_port': '1/1/14'}
        with patch('incident_vlogs.run_query', return_value=[rec]):
            ids = vl.fetch_stop_ids(cfg, ['OLT1'], '', '2026-12-22 10:00:00', '2026-12-22 11:00:00')
        self.assertEqual(ids, {('u1', 'old')})

    def test_latest_stop_replaces_prior_start_and_onu_evidence(self):
        cfg = dict(incidents.DEFAULTS, vlogs_url='https://logs.invalid')
        base = dict(radius_user='subscriber', circuit_port='1/1/5', circuit_llid='26', circuit_device_id='SN1')
        first = dict(base, session_id='old', _time='2026-12-28T12:52:15+03:00')
        second = dict(base, session_id='again', _time='2026-12-28T10:03:25.035319645Z', session_time='588')
        starts = [dict(base, session_id='again', _time='2026-12-28T09:53:36Z')]
        stops = [first]
        def query(_cfg, q, *_args, **_kw):
            return stops if '"status":="Stop"' in q else starts

        with db_conn() as c:
            iid = execute(c, "INSERT INTO incidents (dedup_key,olt,status,started_at,last_signal_at) "
                             "VALUES ('test','OLT','partial',?,?)", (incidents._now(), incidents._now()))
            execute(c, "INSERT INTO incident_sessions (incident_id,skey,login) VALUES (?,'other','other')", (iid,))
        self._anchor_radius_events(iid, first['_time'])
        with patch('incidents.cfg', return_value=cfg), patch('incidents._emit_update'), \
             patch('olt_driver.get_olt_config', return_value=None), patch('incident_vlogs.run_query', side_effect=query):
            def subscriber():
                return incidents.get_incident(iid, login='subscriber')['sessions'][0]
            incidents._store_sessions(iid, [vl.parse_session(cfg, first)])
            with db_conn() as c:
                execute(c, "UPDATE incident_sessions SET onu_up=1,onu_up_at=?,onu_down=1 "
                           "WHERE incident_id=? AND skey='subscriber'", (incidents._now(), iid))
                incidents._save_totals(c, iid)
            incidents.check_recovery(iid)
            self.assertEqual(subscriber()['started_at_utc'], '2026-12-28T09:53:36Z')
            stops.insert(0, second)
            incidents.check_recovery(iid)
            row = subscriber()
            self.assertEqual(row['stopped_at_utc'], '2026-12-28T10:03:25Z')
            self.assertEqual((row['recovered'], row['started_at'], row['onu_up'], row['onu_up_at']), (0, '', 0, ''))
            self.assertEqual(incidents.get_incident(iid)['pending'], 2)
            self.assertEqual(incidents.get_incident(iid)['status'], 'active')
            by_time = incidents.get_incident(iid, session_search='2026-12-28 13:03:25', session_offset=180)
            self.assertEqual([s['login'] for s in by_time['sessions']], ['subscriber'])
            # A late response with older rows cannot roll the outage back.
            incidents._store_sessions(iid, [vl.parse_session(cfg, first)])
            self.assertEqual(subscriber()['stopped_at_utc'], '2026-12-28T10:03:25Z')
            starts.extend([dict(base, session_id='again', _time='2026-12-28T10:04:00Z'),
                           dict(base, session_id='other-line', circuit_llid='27', _time='2026-12-28T10:04:01Z')])
            incidents.check_recovery(iid)
            self.assertFalse(subscriber()['recovered'])
            starts.append(dict(base, session_id='new', _time='2026-12-28T13:05:12+03:00'))
            incidents.check_recovery(iid)
            self.assertEqual(subscriber()['started_at_utc'], '2026-12-28T10:05:12Z')
            latest = vl.fetch_sessions(cfg, ['OLT'], '', 'stop', '', '')
            incidents._store_sessions(iid, latest)
            self.assertEqual(latest[0]['sid'], 'again')
            self.assertEqual(subscriber()['started_at_utc'], '2026-12-28T10:05:12Z')

    def test_manual_archive_refresh_rebuilds_cohort_and_keeps_closure(self):
        from flask import Flask
        from routes.incidents import incidents_bp
        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(incidents_bp)
        client = app.test_client()
        with client.session_transaction() as session:
            session['user'] = 'operator'
        cfg = dict(incidents.DEFAULTS, vlogs_url='https://logs.invalid')
        origin = '2026-01-02 12:40:08'
        closed = '2026-01-02 13:15:00'
        def event(login, time, **extra):
            return dict(radius_user=login, circuit_port='1/1/5', circuit_llid='26',
                        _time=vl.to_utc_iso('2026-01-02 ' + time)) | extra
        stops = [event('early','12:38:07'), event('keep','12:38:08'), event('repeat','12:40:20'),
                 event('end','12:45:08'), event('outside','12:45:09'), event('repeat','13:03:25',session_id='last'),
                 event('end','13:08:00',circuit_llid='27'), event('repeat','13:15:01')]
        starts = [event('repeat','12:53:36',session_id='last'), event('end','13:44:59'), event('keep','13:45:01')]
        def query(_cfg, q, begin, end):
            self.assertEqual(begin, incidents._shift(origin, -cfg['stop_before_min'] * 60))
            if '"status":="Stop"' in q:
                self.assertEqual(end, incidents._shift(closed, 1))
                return stops
            self.assertEqual(end, '2026-01-02 13:45:00')
            return starts
        with db_conn() as c:
            iid = execute(c, "INSERT INTO incidents (dedup_key,olt,status,started_at,last_signal_at,closed_at,"
                             "closed_by,close_reason) VALUES ('x','OLT','closed',?,?,?,'admin','вручную')",
                          (origin, origin, closed))
            executemany(c, "INSERT INTO incident_sessions (incident_id,skey,login,onu,port,stopped_at,started_at,"
                           "recovered,onu_up,onu_up_at) VALUES (?,?,?,'gpon-onu_1/1/5:26','gpon-olt_1/1/5',?,?,1,1,?)",
                        [(iid, k, k, '2026-01-02 '+t, closed, closed) for k,t in
                         [('outside','12:45:09'),('repeat','12:40:20'),('keep','12:38:08')]])
            incidents._save_totals(c, iid)
        url = f'/api/incidents/{iid}/refresh'
        with patch('incidents.cfg', return_value=cfg), patch('incidents._now', return_value='2026-02-01 10:00:00'), \
             patch('olt_driver.get_olt_config', return_value={'community':'x','vendor':'zte'}), \
             patch('incidents._emit_update'), patch('incidents._check_onu') as live, \
             patch('incident_vlogs.run_query', side_effect=query):
            for _ in range(2):
                self.assertEqual(client.post(url).status_code, 200)
                data = incidents.get_incident(iid)
                self.assertEqual((data['status'], data['closed_at'], data['closed_by'], data['close_reason']),
                                 ('closed', closed, 'admin', 'вручную'))
                rows = {r['login']: r for r in data['sessions']}
                self.assertEqual(set(rows), {'repeat','keep','end'})
                self.assertEqual(rows['repeat']['stopped_at'], '2026-01-02 13:03:25')
                self.assertEqual((rows['repeat']['started_at'], rows['repeat']['onu_up']), ('', 0))
                self.assertEqual((rows['keep']['started_at'], rows['keep']['onu_up_at']), ('', closed))
                self.assertEqual(rows['end']['stopped_at'], '2026-01-02 12:45:08')
                self.assertEqual(rows['end']['started_at'], '2026-01-02 13:44:59')
                self.assertEqual((data['sessions_total'], data['sessions_recovered'], data['onu_recovered'],
                                  data['sessions_restored'], data['pending']), (3,1,1,2,2))
            live.assert_not_called()
            with patch('incident_vlogs.run_query', side_effect=TimeoutError()):
                self.assertEqual(client.post(url).status_code, 409)
            with patch('incident_vlogs.run_query', return_value=[]):
                self.assertEqual(client.post(url).status_code, 409)
            self.assertEqual(incidents.get_incident(iid), data)
            cfg.update(stop_before_min=1, stop_after_min=6)
            self.assertEqual(client.post(url).status_code, 200)
            updated = incidents.get_incident(iid)
            self.assertEqual({r['login'] for r in updated['sessions']}, {'repeat', 'end', 'outside'})
            self.assertEqual((updated['status'], updated['closed_at']), ('closed', closed))
            live.assert_not_called()

    def test_zero_stop_window_includes_only_the_initial_second(self):
        origin = '2026-01-02 12:40:08'
        inc = dict(id=1, scope='port', port='gpon-olt_1/1/5', olt='OLT', status='active', started_at=origin)
        settings = {'incidents': dict(stop_before_min=0, stop_after_min=0)}
        with patch('incidents.load_settings', return_value=settings):
            cfg = incidents.cfg()
        def query(_cfg, q, begin, end):
            self.assertEqual(begin, origin)
            self.assertEqual(end, incidents._shift(origin, 1))
            return [dict(radius_user=str(i), circuit_port='1/1/5',
                         _time=vl.to_utc_iso(incidents._shift(origin, i)).replace('Z', '.035319645Z'))
                    for i in (-1, 0, 1)] if '"status":="Stop"' in q else []
        with patch('incidents._now', return_value=origin), patch('incidents._store_sessions') as store, \
             patch('incident_vlogs.run_query', side_effect=query):
            incidents._initial_stops(inc, cfg, ['OLT'])
            self.assertEqual([s['login'] for s in store.call_args.args[1]], ['0'])
        with patch('incidents._now', return_value=incidents._shift(origin, 120)):
            inc.update(status='closed', closed_at=incidents._shift(origin, 30))
            cfg.update(stop_after_min=60)
            self.assertEqual(incidents._radius_window(inc, cfg)[1], inc['closed_at'])

    def test_invalid_stored_stop_offsets_fall_back_to_defaults(self):
        settings = {'incidents': dict(stop_before_min=-1, stop_after_min=0.5)}
        with patch('incidents.load_settings', return_value=settings):
            cfg = incidents.cfg()
        self.assertEqual((cfg['stop_before_min'], cfg['stop_after_min']), (2, 5))

    def test_active_refresh_and_background_use_the_same_first_stop_window(self):
        cfg = dict(incidents.DEFAULTS, vlogs_url='https://logs.invalid', syslog_before_min=60,
                   stop_before_min=3, stop_after_min=7)
        origin = '2026-02-01 09:00:00'
        with db_conn() as c:
            iid = execute(c, "INSERT INTO incidents (dedup_key,olt,scope,status,started_at,last_signal_at) "
                             "VALUES ('x','switch','switch','active',?,?)", (origin, origin))
        def stop(key, shift):
            return dict(radius_user=key, _time=vl.to_utc_iso(incidents._shift(origin, shift)))
        events = [stop('early',-181), stop('legit',-180), stop('last',420),
                  stop('late',421), stop('legit',800)]
        def query(_cfg, q, begin, end, *_args):
            if '"status":="Stop"' in q:
                self.assertEqual(begin, '2026-02-01 08:57:00')
                return events
            return []
        with patch('incidents.cfg', return_value=cfg), patch('incidents._emit_update'), \
             patch('incidents._now', return_value='2026-02-01 09:30:00'), \
             patch('incidents.host_alive', return_value=True), patch('incident_vlogs.run_query', side_effect=query):
            incidents.enrich(iid, force=True)
            self.assertEqual(incidents.get_incident(iid)['sessions_total'], 2)
            incidents.check_recovery(iid)
            self.assertEqual([s['login'] for s in incidents.get_incident(iid)['sessions']], ['last','legit'])
            with db_conn() as c:
                execute(c, "INSERT INTO incident_sessions (incident_id,skey,login) VALUES (?,'late','late')", (iid,))
            self.assertTrue(incidents.refresh_incident(iid))
            detail = incidents.get_incident(iid)
            self.assertEqual((detail['status'], detail['pending']), ('active',2))
            self.assertEqual([(s['login'], s['stopped_at']) for s in detail['sessions']],
                             [('last','2026-02-01 09:07:00'), ('legit','2026-02-01 09:13:20')])

    def test_complete_radius_fetch_splits_a_full_response_and_rejects_bad_time(self):
        cfg = dict(incidents.DEFAULTS)
        begin, end = '2026-02-01 09:00:00', '2026-02-01 09:10:00'
        first = dict(radius_user='one', _time=vl.to_utc_iso(begin))
        last = dict(radius_user='two', _time=vl.to_utc_iso(end))
        with patch('incident_vlogs.run_query', side_effect=[[first]*5000, [first], [last]]) as query:
            rows = vl.fetch_sessions(cfg, ['olt'], '', 'stop', begin, end, complete=True)
            self.assertEqual([s['login'] for s in rows], ['one','two'])
            self.assertEqual(query.call_args_list[1].args[3], query.call_args_list[2].args[2])
        with patch('incident_vlogs.run_query', return_value=[dict(first, _time='bad')]):
            with self.assertRaises(ValueError):
                vl.fetch_sessions(cfg, ['olt'], '', 'stop', begin, end, complete=True)

    def test_group_rebuild_rolls_back_all_children_on_failure(self):
        cfg = dict(incidents.DEFAULTS, vlogs_url='https://logs.invalid')
        now = '2026-01-02 12:00:00'
        with db_conn() as c:
            def insert(name, scope, parent=0):
                return execute(c, "INSERT INTO incidents (dedup_key,olt,scope,parent_id,status,started_at,"
                                  "last_signal_at,closed_at) VALUES (?,?,?,?,'closed',?,?,?)",
                               (name,name,scope,parent,now,now,'2026-01-02 13:00:00'))
            root = insert('Group','rca')
            one = insert('one','olt',root)
            two = insert('two','switch',root)
            execute(c, "INSERT INTO incident_sessions (incident_id,skey,login) VALUES (?,'old','old')", (one,))
        response = [{'radius_user':'shared','_time':vl.to_utc_iso(now)}]
        def query(_cfg, q, *_args):
            return response if '"status":="Stop"' in q or 'two' in q else []
        with patch('incidents.cfg', return_value=cfg), patch('incidents._emit_update'), \
             patch('incidents._now', return_value='2026-02-01 10:00:00'), \
             patch('olt_driver.get_olt_config', return_value=None), patch('incident_vlogs.run_query', side_effect=query):
            before = incidents.get_incident(root)
            with patch('incident_vlogs.run_query', side_effect=[[], [], response, []]):
                with self.assertRaises(incidents.IncidentRefreshError):
                    incidents.refresh_incident(root)
            self.assertEqual(incidents.get_incident(root), before)
            self.assertTrue(incidents.refresh_incident(root))
            group = incidents.get_incident(root)
            self.assertEqual((group['sessions_total'], group['pending'], group['status']), (1,1,'closed'))
            self.assertEqual(incidents.get_incident(one)['pending'], 1)
            self.assertEqual(incidents.get_incident(two)['pending'], 0)

    def test_browser_date_boundaries_and_absolute_session_times(self):
        self.assertEqual(vl.to_utc_iso(incidents._date_bound('2026-12-28', '00:00:00', 180)),
                         '2026-12-27T21:00:00Z')
        self.assertEqual(vl.to_utc_iso(incidents._date_bound('2026-12-28', '23:59:59', -300)),
                         '2026-12-29T04:59:59Z')
        self.assertEqual(vl.to_local('2026-12-28T13:03:25+03:00'), vl.to_local('2026-12-28T10:03:25Z'))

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
        self._anchor_radius_events(iid)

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

    def test_start_received_before_stop_counts_as_recovered(self):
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
                    'fingerprint': 'fp-vl-early',
                }]
            })
        iid = res['created'][0]
        self._anchor_radius_events(iid)

        stop_rows = [
            {'_time': '2026-12-16T12:00:01Z', 'circuit_node': 'OLT_Pokrov', 'circuit_port': '1/2/7',
             'circuit_llid': '5', 'radius_user': 'sub_alpha', 'session_id': 'old', 'client_mac': '00:11:22:33:44:55'},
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
                return [stop_rows[0] | {'_time': '2026-12-16T11:59:30Z', 'status': 'Start', 'session_id': 'new'}]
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

    def test_recently_closed_old_incident_is_first_before_archive_limit(self):
        started = '2026-01-01 10:00:00'
        with db_conn() as c:
            execute(c, 'INSERT INTO incidents (dedup_key, olt, started_at, last_signal_at) '
                       'VALUES (?,?,?,?)', ('old', 'OLT1', started, started))
            iid = fetchone(c, 'SELECT id FROM incidents')['id']
            executemany(c, 'INSERT INTO incidents (dedup_key, olt, started_at, last_signal_at, status, closed_at) '
                           'VALUES (?,?,?,?,?,?)', [
                (str(n), 'OLT2', started, started, 'recovered', '2026-02-01 12:00:00') for n in range(201)
            ])
        with patch('incidents._now', return_value='2026-03-01 23:59:59'), patch('incidents._emit'):
            self.assertTrue(incidents.close_incident(iid, 'operator', 'проверено'))
        rows = incidents.list_incidents(archive=True)
        self.assertEqual(len(rows), 200)
        self.assertEqual(rows[0]['id'], iid)
        self.assertGreater(rows[1]['id'], rows[2]['id'])
        last = incidents.incident_page(True, page=99, per_page=50)
        self.assertEqual((last['page'], last['total'], len(last['incidents'])), (5, 202, 2))
        self.assertEqual(last['incidents'][0]['id'], iid + 2)
        self.assertNotIn(iid, [r['id'] for r in incidents.list_incidents(True, sort='id')])
        self.assertEqual(incidents.list_incidents(True, sort='id', order='asc')[0]['id'], iid)
        dates = dict(archive=True, date_from='2026-03-01', date_to='2026-03-01')
        self.assertFalse(incidents.list_incidents(**dates))
        self.assertEqual([r['id'] for r in incidents.list_incidents(**dates, by_closure=True)], [iid])

    def test_incident_login_api_uses_exact_radius_login_in_archive(self):
        from flask import Flask
        from routes.incidents import incidents_bp

        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(incidents_bp)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['user'] = 'operator'
        with db_conn() as c:
            iid = execute(c, "INSERT INTO incidents (dedup_key, olt, status, started_at, last_signal_at) "
                             "VALUES ('old','OLT1','closed','2026-03-01 10:00:00','2026-03-01 10:01:00')")
            executemany(c, 'INSERT INTO incident_sessions (incident_id,skey,login,recovered) VALUES (?,?,?,?)',
                        [(iid, 'аб_%+1', 'Аб_%+1', 0), (iid, 'other', 'other', 1), (iid, 'no-login', '', 0)])
        query = {'login': 'АБ_%+1'}
        self.assertEqual(client.get('/api/incidents', query_string=query).json['total'], 0)
        result = client.get('/api/incidents', query_string=dict(query, archive=1, search='olt1')).json
        row, = result['incidents']
        self.assertEqual((row['id'], row['login_recovered']), (iid, 0))
        for value in ('Аб_', 'Аб_%', 'no-login', 'other1', "' OR 1=1 --"):
            res = client.get('/api/incidents', query_string={'archive': 1, 'login': value})
            self.assertEqual(res.json['total'], 0)
        detail = client.get(f'/api/incidents/{iid}', query_string=query).json
        self.assertEqual(detail['session_login'], query['login'])
        self.assertEqual([s['login'] for s in detail['sessions']], ['Аб_%+1'])

    def test_session_state_filters_and_counts(self):
        from flask import Flask
        from routes.incidents import incidents_bp

        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(incidents_bp)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['user'] = 'operator'
        with db_conn() as c:
            iid = execute(c, "INSERT INTO incidents (dedup_key, olt, started_at, last_signal_at) "
                             "VALUES ('test','OLT1','2026-03-01 10:00:00','2026-03-01 10:01:00')")
            executemany(c, 'INSERT INTO incident_sessions (incident_id,skey,login,recovered,onu_up) '
                           'VALUES (?,?,?,?,?)', [(iid, str(n), f'user{n}', int(n < 191), int(n not in (190, 193)))
                                                 for n in range(194)])
            incidents._save_totals(c, iid)
        url = f'/api/incidents/{iid}'
        counts = dict(all=194, pending=3, none=1, onu_only=2, start_only=1, both=190, mixed=0)
        for state, count in counts.items():
            detail = client.get(url, query_string={'session_state': state}).json
            self.assertEqual(detail['session_counts'], counts)
            self.assertEqual((detail['sessions_restored'], detail['onu_recovered'], detail['sessions_recovered']),
                             (193, 192, 191))
            self.assertEqual(len(detail['sessions']), count)
            if state not in ('all', 'pending', 'mixed'):
                self.assertEqual({(s['recovered'], s['onu_up']) for s in detail['sessions']},
                                 {('start' in state or state == 'both', 'onu' in state or state == 'both')})
        detail = client.get(url + '?subscriber=user19&session_state=start_only').json
        self.assertEqual(detail['session_counts']['all'], 5)
        self.assertEqual([s['login'] for s in detail['sessions']], ['user190'])
        self.assertEqual(client.get(url + '?session_state=unknown').status_code, 400)
        self.assertEqual(client.get(url + '?session_page=abc').status_code, 400)
        self.assertEqual(client.get(url + '?session_per_page=abc').status_code, 400)
        self.assertEqual(client.get(url + '?session_state=both&pending_page=1').status_code, 400)
        with db_conn() as c:
            execute(c, "UPDATE incident_sessions SET port='gpon-olt_1/1/1' WHERE incident_id=?", (iid,))
            execute(c, "UPDATE incident_sessions SET port='gpon-olt_1/1/2', mac='abcd.0000.1234', cause='Питание' "
                       "WHERE incident_id=? AND login='user189'", (iid,))
        page = client.get(url + '?session_per_page=10&session_page=20').json
        self.assertEqual((page['session_page'], page['session_per_page'], len(page['sessions'])), (20, 10, 4))
        self.assertIn('user189', [s['login'] for s in page['sessions']])
        for search in ('USER189', 'ab:cd:00', 'питание'):
            detail = client.get(url, query_string=dict(session_per_page=10, session_page=20,
                                session_port='gpon-olt_1/1/2', session_search=search, session_state='both')).json
            self.assertEqual([s['login'] for s in detail['sessions']], ['user189'])
            self.assertEqual(detail['session_page'], 1)
            self.assertEqual(detail['session_counts']['all'], 1)
            self.assertEqual(detail['session_ports'], ['gpon-olt_1/1/1', 'gpon-olt_1/1/2'])
        empty = client.get(url + '?session_search=user189&session_port=gpon-olt_1/1/1').json
        self.assertEqual(empty['session_counts']['all'], 0)
        self.assertEqual(len(empty['session_ports']), 2)

    def test_subscriber_query_is_literal_and_mac_requires_a_mac_fragment(self):
        with db_conn() as c:
            iid = execute(c, "INSERT INTO incidents (dedup_key, olt, started_at, last_signal_at) "
                             "VALUES ('test','OLT1','2026-03-01 10:00:00','2026-03-01 10:01:00')")
            executemany(c, 'INSERT INTO incident_sessions (incident_id,skey,login,mac,onu,port) '
                           'VALUES (?,?,?,?,?,?)', [
                (iid, '1', 'other', 'AA:BB:CC:00:00:00', '', ''),
                (iid, '2', 'Иван_%', '', 'gpon-onu_1/1/1:8', '1/1/1')])
        for query, expected in [('ivan', []), ('AA-BB', ['other']), ('aabb.cc', ['other']),
                                ('ИВА', ['Иван_%']), ('_%', ['Иван_%']), ('1/1/1:8', ['Иван_%'])]:
            with self.subTest(query=query):
                result = incidents.incident_page(subscriber=query)
                self.assertEqual(result['total'], int(bool(expected)))
                detail = incidents.get_incident(iid, subscriber=query)
                self.assertEqual([s['login'] for s in detail['sessions']], expected)

    def test_incident_sort_api(self):
        from flask import Flask
        from routes.incidents import incidents_bp

        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(incidents_bp)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['user'] = 'operator'
        with db_conn() as c:
            executemany(c, 'INSERT INTO incidents (dedup_key, olt, started_at, last_signal_at, '
                           'peak_stops, recovery_pct, status, closed_at, cause_tag, close_reason) '
                           "VALUES (?,?,'2026-01-01 00:00:00','2026-01-01 00:00:00',?,?,?,?,?,?)", [
                ('a', 'OLT3', 2, 9, 'active', '', 'mass_los', ''),
                ('b', 'OLT1', 10, 100, 'partial', '', 'mass_dying_gasp', ''),
                ('c', 'OLT2', 4, -1, 'active', '', '', ''),
                ('d', 'OLT4', 5, 0, 'closed', '2026-03-01 10:00:00', '', 'Ручное закрытие'),
                ('e', 'OLT5', 1, 100, 'recovered', '2026-02-01 10:00:00', '', 'auto'),
            ])

        def objects(query):
            res = client.get('/api/incidents?' + query)
            self.assertEqual(res.status_code, 200)
            return [r['olt'] for r in res.get_json()['incidents']]

        self.assertEqual(objects(''), ['OLT2', 'OLT1', 'OLT3'])
        self.assertEqual(objects('sort=title&order=asc'), ['OLT1', 'OLT2', 'OLT3'])
        self.assertEqual(objects('sort=peak_stops&order=desc'), ['OLT1', 'OLT2', 'OLT3'])
        self.assertEqual(objects('sort=recovery_pct&order=asc'), ['OLT3', 'OLT1', 'OLT2'])
        self.assertEqual(objects('sort=recovery_pct&order=desc'), ['OLT1', 'OLT3', 'OLT2'])
        self.assertEqual(objects('sort=cause_tag&order=desc')[0], 'OLT3')
        self.assertEqual(objects('archive=1&sort=status&order=asc'), ['OLT5', 'OLT4'])
        self.assertEqual(objects('archive=1&sort=close_reason&order=asc'), ['OLT5', 'OLT4'])
        self.assertEqual(objects('archive=1&sort=closed_at&order=asc'), ['OLT5', 'OLT4'])
        self.assertEqual(objects('archive=1&date_field=closed_at&from=2026-03-01'), ['OLT4'])
        self.assertEqual(objects('archive=1&per_page=1&page=2'), ['OLT5'])
        self.assertEqual(objects('archive=1&search=ручное'), ['OLT4'])
        self.assertEqual(objects('search=olt1&per_page=1'), ['OLT1'])
        self.assertEqual(objects('search=OLT_'), [])
        first = client.get('/api/incidents?per_page=1').get_json()
        self.assertEqual((first['page'], first['per_page'], first['total']), (1, 1, 3))
        self.assertEqual(objects('search=%23' + str(first['incidents'][0]['id'])), ['OLT2'])
        url = '/api/incidents/' + str(first['incidents'][0]['id'])
        self.assertEqual(client.post(url + '/close', json={'reason': '  '}).status_code, 400)
        self.assertEqual(client.get(url + '?pending_page=abc').status_code, 400)
        self.assertEqual(client.get(url + '?pending_page=1').get_json()['pending_total'], 0)
        for invalid in ('sort=other', 'sort=closed_at', 'sort=id,olt', 'order=asc%20LIMIT%201',
                        'page=foo', 'per_page=bar'):
            self.assertEqual(client.get('/api/incidents?' + invalid).status_code, 400)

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

    def test_store_sessions_deduplicates_and_retries_mariadb_1213_deadlock(self):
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
                    },
                    'annotations': {},
                    'fingerprint': 'fp-deadlock',
                }]
            })
        iid = res['created'][0]
        self._anchor_radius_events(iid)

        stop_rows = [
            {'_time': '2026-12-16T12:00:02Z', 'circuit_node': 'OLT_Pokrov', 'circuit_port': '1/2/7',
             'circuit_llid': '9', 'radius_user': 'sub_z', 'client_mac': '00:11:22:33:44:99'},
            {'_time': '2026-12-16T12:00:01Z', 'circuit_node': 'OLT_Pokrov', 'circuit_port': '1/2/7',
             'circuit_llid': '2', 'radius_user': 'sub_a', 'client_mac': '00:11:22:33:44:22'},
        ]
        import db as dbmod
        real_executemany = dbmod.executemany
        attempts = {'n': 0}

        def flaky_executemany(cn, sql, params_seq):
            if 'incident_sessions' in sql and attempts['n'] == 0:
                attempts['n'] += 1
                raise RuntimeError(1213, 'Deadlock found when trying to get lock; try restarting transaction')
            return real_executemany(cn, sql, params_seq)

        with patch('incidents.cfg', return_value=cfg), \
             patch('incidents.load_settings', return_value={'olts': [{'name': 'OLT_Pokrov', 'host': '10.21.108.2', 'vendor': 'zte'}]}), \
             patch('incidents.host_alive', return_value=True), \
             patch('db.executemany', side_effect=flaky_executemany), \
             patch('incident_vlogs.run_query', side_effect=lambda _c, q, *_a, **_kw: stop_rows if '"status":="Stop"' in q else []):
            incidents.enrich(iid, force=True)
            # Second overlapping enrichment must cleanly ignore duplicates
            incidents.enrich(iid, force=True)

        self.assertEqual(attempts['n'], 1)
        detail = incidents.get_incident(iid)
        self.assertEqual(detail['enrich_error'], '')
        self.assertEqual(detail['sessions_total'], 2)
        self.assertEqual({s['login'] for s in detail['sessions']}, {'sub_a', 'sub_z'})

    def test_incident_socket_notifications_carry_olt_and_clickable_toast(self):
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
                    },
                    'annotations': {},
                    'fingerprint': 'fp-notify',
                }]
            })
        iid = res['created'][0]

        emitted = []
        with patch('incidents._emit', side_effect=lambda ev, data: emitted.append((ev, dict(data)))), \
             patch('incidents._send'):
            incidents._notify_new(iid)
            incidents._mark_recovered(iid, by_alert=True)

        ev_new, data_new = emitted[0]
        self.assertEqual(ev_new, 'incident_new')
        self.assertEqual(data_new['olt'], 'OLT_Pokrov')
        self.assertEqual(data_new['port'], 'gpon-olt_1/2/7')
        self.assertEqual(data_new['title'], 'OLT_Pokrov gpon-olt_1/2/7')

        ev_upd, data_upd = emitted[1]
        self.assertEqual(ev_upd, 'incident_update')
        self.assertEqual(data_upd['status'], 'recovered')
        self.assertEqual(data_upd['close_reason'], 'Восстановлено по алерту VictoriaLogs')
        self.assertEqual(data_upd['olt'], 'OLT_Pokrov')
        self.assertEqual(data_upd['port'], 'gpon-olt_1/2/7')
        self.assertEqual(data_upd['title'], 'OLT_Pokrov gpon-olt_1/2/7')

        with open(os.path.join(_ROOT, 'static', 'js', 'main.js'), encoding='utf-8') as f:
            js = f.read()
        self.assertIn('function _incTargetText(', js)
        self.assertIn('function _incOpenFromToast(', js)
        self.assertIn('toast-wide', js)
        self.assertIn("'Восстановлена' : 'Закрыта'", js)
        self.assertIn("['active','partial','merged','recovered','closed'].includes(i.status)", js)
        self.assertIn('function incCollapse(', js)
        self.assertIn('function _incMountCard(', js)
        self.assertIn('tr.inc-detail-row', open(os.path.join(_ROOT, 'static', 'css', 'style.css'), encoding='utf-8').read())
        self.assertIn("insertAdjacentElement('afterend', detailTr)", js)
        # Clicking an incident row must toggle inline without scrolling down to #inc-card
        self.assertNotIn("getElementById('inc-card').scrollIntoView", js)

    def test_recovered_incident_reconciles_vlogs_start_dates_and_preserves_closed_at(self):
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
                    },
                    'annotations': {},
                    'fingerprint': 'fp-recov-start',
                }]
            })
        iid = res['created'][0]
        self._anchor_radius_events(iid)

        stop_rows = [
            {'_time': '2026-12-16T12:00:01Z', 'circuit_node': 'OLT_Pokrov', 'circuit_port': '1/2/7',
             'circuit_llid': '5', 'radius_user': 'sub_alpha', 'client_mac': '00:11:22:33:44:55'},
        ]
        ocfg = {'name': 'OLT_Pokrov', 'host': '10.21.108.2', 'vendor': 'zte'}
        with patch('incidents.cfg', return_value=cfg), \
             patch('olt_driver.get_olt_config', return_value=ocfg), \
             patch('incidents.host_alive', return_value=False), \
             patch('incident_vlogs.run_query', side_effect=lambda _c, q, *_a, **_kw: stop_rows if '"status":="Stop"' in q else []):
            incidents.enrich(iid, force=True)

        with patch('incidents.cfg', return_value=cfg), \
             patch('incidents._emit'), patch('incidents._send'), patch('incidents.threading.Thread'):
            rec_res = incidents.process_webhook({
                'alerts': [{
                    'status': 'firing',
                    'labels': {
                        'alertname': 'RadiusRecovered',
                        'severity': 'normal',
                        'instance': 'OLT_Pokrov-1/2/7',
                        'service': 'radius',
                    },
                    'annotations': {},
                    'fingerprint': 'fp-recov-normal',
                }]
            })
        self.assertEqual(rec_res['recovery_checks'], [iid])

        mid = incidents.get_incident(iid)
        self.assertEqual(mid['status'], 'recovered')
        self.assertEqual(mid['olt_reach'], 'down')
        self.assertEqual(mid['close_reason'], 'Восстановлено по алерту VictoriaLogs')
        self.assertEqual(mid['pending'], 1)
        orig_closed_at = mid['closed_at']
        self.assertTrue(orig_closed_at)
        self.assertEqual(mid['sessions'][0]['started_at'], '')

        start_rows = [stop_rows[0] | {'_time': '2026-12-16T12:05:30Z', 'status': 'Start'}]
        with patch('incidents.cfg', return_value=cfg), \
             patch('olt_driver.get_olt_config', return_value=ocfg), \
             patch('incidents.host_alive', return_value=True), \
             patch('incidents._emit') as mock_emit, \
             patch('incident_vlogs.run_query', side_effect=lambda _c, q, *_a, **_kw: start_rows if '"status":="Start"' in q else stop_rows):
            self.assertTrue(incidents.refresh_incident(iid))

        after = incidents.get_incident(iid)
        self.assertEqual(after['status'], 'recovered')
        self.assertEqual(after['closed_at'], orig_closed_at)
        self.assertEqual(after['closed_by'], 'auto')
        self.assertEqual(after['close_reason'], mid['close_reason'])
        self.assertEqual(after['pending'], 0)
        self.assertEqual(after['sessions_recovered'], 1)
        self.assertEqual(after['recovery_pct'], 100)
        self.assertEqual(after['olt_reach'], 'down')
        self.assertEqual(after['sessions'][0]['recovered'], 1)
        self.assertTrue(after['sessions'][0]['started_at'])
        self.assertTrue(mock_emit.called)

    def test_cause_detection_combined_los_gpon_alert_mixed_and_fast_recovery(self):
        cfg = dict(incidents.DEFAULTS, notify_delay_sec=0)
        # 1) Combined LOS + LOSi above mass_ratio sets mass_los
        with patch('incidents.cfg', return_value=cfg), patch('incidents.threading.Thread'):
            r1 = incidents.process_webhook({
                'alerts': [{
                    'status': 'firing',
                    'labels': {'alertname': 'RadiusMassDisconnectsOlt', 'severity': 'critical',
                               'instance': 'OLT_Pokrov', 'service': 'radius'},
                    'annotations': {}, 'fingerprint': 'fp-comb-los',
                }]
            })
        iid1 = r1['created'][0]
        mixed_los = {'total': 138, 'causes': {'LOSi': 71, 'LOS': 38, 'DyingGasp': 29}, 'mass': '', 'ratio': 0.51}
        with patch('incidents.cfg', return_value=cfg), \
             patch('olt_driver.get_olt_config', return_value={'name': 'OLT_Pokrov', 'host': '10.21.108.2', 'community': 'pub', 'vendor': 'zte'}), \
             patch('incidents.host_alive', return_value=True), \
             patch('incidents._snmp_summary', return_value=mixed_los):
            incidents.enrich(iid1, force=True)
        d1 = incidents.get_incident(iid1)
        self.assertEqual(d1['cause_tag'], 'mass_los')
        self.assertIn('109 из 138', d1['cause_note'])

        # 2) GponMassLosi alert fallback when SNMP returns 0 after quick recovery
        with patch('incidents.cfg', return_value=cfg), patch('incidents.threading.Thread'):
            r2 = incidents.process_webhook({
                'alerts': [{
                    'status': 'firing',
                    'labels': {'alertname': 'GponMassLosiOlt', 'severity': 'critical',
                               'instance': 'OLT_Horosino', 'service': 'gpon'},
                    'annotations': {}, 'fingerprint': 'fp-gpon-alert',
                }]
            })
        iid2 = r2['created'][0]
        with patch('incidents.cfg', return_value=cfg), \
             patch('olt_driver.get_olt_config', return_value={'name': 'OLT_Horosino', 'host': '10.5.0.10', 'community': 'pub', 'vendor': 'zte'}), \
             patch('incidents.host_alive', return_value=True), \
             patch('incidents._snmp_summary', return_value={'total': 0, 'causes': {}, 'mass': '', 'ratio': 0.0}):
            incidents.enrich(iid2, force=True)
        d2 = incidents.get_incident(iid2)
        self.assertEqual(d2['cause_tag'], 'mass_los')
        self.assertIn('GponMassLosi', d2['cause_note'])

        # 3) Fast-recovered incident (recovered before initial enrich) still runs initial OLT/SNMP enrichment
        with patch('incidents.cfg', return_value=cfg), patch('incidents.threading.Thread'):
            r3 = incidents.process_webhook({
                'alerts': [{
                    'status': 'firing',
                    'labels': {'alertname': 'RadiusMassDisconnects', 'severity': 'warning',
                               'instance': 'OLT_Pokrov-1/2/1', 'service': 'radius'},
                    'annotations': {}, 'fingerprint': 'fp-fast-fire',
                }]
            })
            iid3 = r3['created'][0]
            incidents.process_webhook({
                'alerts': [{
                    'status': 'firing',
                    'labels': {'alertname': 'RadiusRecovered', 'severity': 'normal',
                               'instance': 'OLT_Pokrov-1/2/1', 'service': 'radius'},
                    'annotations': {}, 'fingerprint': 'fp-fast-rec',
                }]
            })
        dg_snmp = {'total': 10, 'causes': {'DyingGasp': 10}, 'mass': 'DyingGasp', 'ratio': 1.0}
        with patch('incidents.cfg', return_value=cfg), \
             patch('olt_driver.get_olt_config', return_value={'name': 'OLT_Pokrov', 'host': '10.21.108.2', 'community': 'pub', 'vendor': 'zte'}), \
             patch('incidents.host_alive', return_value=True), \
             patch('incidents._snmp_summary', return_value=dg_snmp):
            incidents.enrich(iid3, force=True, allow_recovered=True)
        d3 = incidents.get_incident(iid3)
        self.assertEqual(d3['status'], 'recovered')
        self.assertEqual(d3['olt_reach'], 'up')
        self.assertEqual(d3['cause_tag'], 'mass_dying_gasp')

        # 4) Mixed / Unknown SNMP below mass threshold populates clear cause_note without fake cause_tag
        with patch('incidents.cfg', return_value=cfg), patch('incidents.threading.Thread'):
            r_mix = incidents.process_webhook({
                'alerts': [{
                    'status': 'firing',
                    'labels': {'alertname': 'RadiusMassDisconnectsOlt', 'severity': 'critical',
                               'instance': 'OLT_SNT_Sokol', 'service': 'radius'},
                    'annotations': {}, 'fingerprint': 'fp-mixed',
                }]
            })
        iid_mix = r_mix['created'][0]
        mixed = {'total': 39, 'causes': {'LOS': 19, 'DyingGasp': 19, 'LOSi': 1}, 'mass': '', 'ratio': 0.49}
        with patch('incidents.cfg', return_value=cfg), \
             patch('olt_driver.get_olt_config', return_value={'name': 'OLT_SNT_Sokol', 'host': '10.21.105.6', 'community': 'pub', 'vendor': 'zte'}), \
             patch('incidents.host_alive', return_value=True), \
             patch('incidents._snmp_summary', return_value=mixed):
            incidents.enrich(iid_mix, force=True)
        d_mix = incidents.get_incident(iid_mix)
        self.assertEqual(d_mix['cause_tag'], '')
        self.assertIn('LOS: 19', d_mix['cause_note'])
        self.assertIn('DyingGasp: 19', d_mix['cause_note'])

        # 5) Service-owned OltRpcBadRequest must not falsely blame Connection Service availability
        from olt_rpc.adapter import OltRpcBadRequest
        with patch.dict(os.environ, {'OLT_RPC_TOKEN': 't' * 32}), \
             patch('incidents.cfg', return_value=cfg), \
             patch('olt_service.ownership.flask_owns_olt_connections', return_value=False), \
             patch('olt_driver.get_olt_config', side_effect=ValueError('missing')), \
             patch('olt_rpc.adapter.OltReadOnlyRpcAdapter.incidents_olt_enrichment',
                   side_effect=OltRpcBadRequest('bad port')):
            with patch('incidents.threading.Thread'):
                r4 = incidents.process_webhook({
                    'alerts': [{
                        'status': 'firing',
                        'labels': {'alertname': 'RadiusMassDisconnects', 'severity': 'warning',
                                   'instance': 'OLT_BDCM-epon0/2', 'service': 'radius'},
                        'annotations': {}, 'fingerprint': 'fp-bad-req',
                    }]
                })
            iid4 = r4['created'][0]
            incidents.enrich(iid4, force=True)
        d4 = incidents.get_incident(iid4)
        self.assertNotEqual(d4['olt_reach'], 'unknown_service')
        self.assertNotIn('Connection Service недоступен', d4['cause_note'])
        self.assertIn('Connection Service (параметры)', d4['enrich_error'])

        # 6) SNMP get_port_offline_info_snmp retries offline_cause walk on transient error
        import asyncio
        import snmp
        class FakeSess:
            calls = {'cause': 0}
            def __init__(self, prefix_behavior):
                self._b = prefix_behavior
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False
            async def getbulk(self, base):
                if base.startswith(snmp._ZTE_GPON_ONU_LAST_OFFLINE):
                    yield f"{base}.1", "2026-12-17 01:00:00"
                    return
                FakeSess.calls['cause'] += 1
                if FakeSess.calls['cause'] == 1:
                    raise TimeoutError("transient timeout")
                yield f"{base}.1", 9  # DyingGasp

        async def _fake_profile(*_a):
            return snmp._ZTE_PROFILES['c300']

        with patch('snmp._profile', side_effect=_fake_profile), \
             patch('snmp.zte_onu_iface_to_oid', return_value=268500992), \
             patch('snmp._session', side_effect=lambda *a, **kw: FakeSess(a)):
            res_snmp = asyncio.run(snmp.get_port_offline_info_snmp('192.0.2.10', 'pub', 'gpon-olt_1/1/1', 2.0))
        self.assertEqual(res_snmp, {1: {'time': '2026-12-17 01:00:00', 'cause': 'DyingGasp'}})

        # 7) UI badges show explanatory statuses for non-PON-mass cases
        with open(os.path.join(_ROOT, 'static', 'js', 'main.js'), encoding='utf-8') as f:
            js = f.read()
        self.assertIn('OLT нет в настройках', js)
        self.assertIn('SNMP: Unknown', js)
        self.assertIn('нет офлайна ONU', js)
