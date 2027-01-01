import datetime
import unittest
from unittest.mock import patch

import incidents
from db import db_conn, execute, executemany, fetchall, fetchone, init_db


class AlertmanagerWebhookTests(unittest.TestCase):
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
        self.cfg = dict(incidents.DEFAULTS)

    def _payload(self, alertname, instance, severity, fingerprint, description='За 90 секунд: 23 уникальных абонентов.'):
        return {
            'version': '4',
            'status': 'firing',
            'commonLabels': {'environment': 'Point', 'service': 'radius'},
            'alerts': [{
                'status': 'firing',
                'labels': {
                    'alertname': alertname,
                    'severity': severity,
                    'instance': instance,
                    'timeout': '172800',
                    'description': description,
                },
                'annotations': {},
                'fingerprint': fingerprint,
            }],
        }

    def _process(self, payload):
        with patch('incidents.cfg', return_value=self.cfg), \
             patch('incidents.threading.Thread'):
            return incidents.process_webhook(payload)

    def test_instance_selects_olt_and_port_scopes(self):
        result = self._process(self._payload(
            'RadiusMassDisconnectsOlt', 'OLT_Fedotovo', 'critical', 'fp-olt'))
        result.update(self._process(self._payload(
            'RadiusMassDisconnects', 'OLT_Fedotovo-3', 'warning', 'fp-port')))

        self.assertEqual(result['skipped'], 0)
        with db_conn() as c:
            rows = fetchall(c, 'SELECT olt, port, scope, peak_stops, timeout_sec '
                               'FROM incidents ORDER BY id')
        self.assertEqual([(r['olt'], r['port'], r['scope']) for r in rows], [
            ('OLT_Fedotovo', '', 'olt'), ('OLT_Fedotovo', '3', 'port')])
        self.assertEqual([r['peak_stops'] for r in rows], [23, 23])
        self.assertEqual([r['timeout_sec'] for r in rows], [172800, 172800])

    def test_normal_severity_recovers_matching_alert(self):
        self._process(self._payload(
            'RadiusMassDisconnectsOlt', 'OLT_Fedotovo', 'critical', 'fp-open'))
        recovery = self._payload(
            'RadiusRecoveredOlt', 'OLT_Fedotovo', 'normal', 'fp-recovery')
        result = self._process(recovery)

        with db_conn() as c:
            row = fetchone(c, 'SELECT status, close_reason FROM incidents LIMIT 1')
        self.assertEqual(result['skipped'], 0)
        self.assertEqual(row['status'], 'recovered')
        self.assertEqual(row['close_reason'], 'Восстановлено по алерту VictoriaLogs')

    def test_explicit_recovery_archives_partial_without_inventing_starts(self):
        self.cfg.update(vlogs_url='https://logs.invalid')
        iid = self._stale('OLT', 204, 182)
        with db_conn() as c:
            execute(c, "UPDATE incidents SET scope='olt' WHERE id=?", (iid,))
            execute(c, "INSERT INTO incident_alerts (incident_id,alertname,received_at) "
                       "VALUES (?,'RadiusMassDisconnectsOlt','2020-01-01 01:00:00')", (iid,))
        with patch('incidents._emit'), patch('incidents.threading.Thread'):
            incidents._close_expired_incidents()
        self.assertTrue(incidents.get_incident(iid)['needs_attention'])
        self.assertEqual(self._process(self._payload(
            'GponMassLosiOltRecovered', 'OLT', 'normal', 'wrong-rule'))['skipped'], 1)
        self.assertEqual(incidents.get_incident(iid)['status'], 'partial')
        alert = self._payload('RadiusRecoveredOlt', 'OLT', 'normal', 'normal')
        self.assertEqual(self._process(alert)['recovery_checks'], [iid])
        self.assertEqual(self._process(alert)['deduplicated'], 1)
        self.assertFalse(incidents.list_incidents())
        row, = incidents.list_incidents(True)
        self.assertEqual((row['status'], row['close_reason'], row['needs_attention']),
                         ('recovered', 'Восстановлено по алерту VictoriaLogs', 0))
        self.assertEqual((row['sessions_total'], row['sessions_recovered'], row['pending']), (204, 182, 22))
        detail = incidents.get_incident(iid, pending_page=1)
        self.assertEqual({s['login'] for s in detail['sessions']}, {f'user{i}' for i in range(182, 204)})

    def test_recovery_alert_for_one_port_does_not_close_sibling(self):
        self.cfg.update(vlogs_url='https://logs.invalid')
        ids = [self._process(self._payload('RadiusMassDisconnects', 'OLT-' + port, 'warning',
                                           'open-' + port))['created'][0] for port in ('1', '2')]
        with db_conn() as c:
            master = execute(c, "INSERT INTO incidents (dedup_key,olt,scope,started_at,last_signal_at) "
                             "VALUES ('rca','OLT','rca','2020-01-01 01:00:00','2020-01-01 01:00:00')")
            execute(c, "UPDATE incidents SET status='merged',parent_id=? WHERE id IN (?,?)", (master, *ids))
        self._process(self._payload('RadiusRecovered', 'OLT-1', 'normal', 'rec-1'))
        self.assertEqual(incidents.get_incident(ids[0])['status'], 'recovered')
        self.assertEqual(incidents.get_incident(ids[1])['status'], 'merged')
        self.assertEqual(incidents.get_incident(master)['status'], 'active')
        self._process(self._payload('RadiusRecovered', 'OLT-2', 'normal', 'rec-2'))
        self.assertEqual(incidents.get_incident(master)['close_reason'], 'Восстановлено по алерту VictoriaLogs')

    def test_fingerprint_retry_is_idempotent(self):
        payload = self._payload(
            'RadiusMassDisconnectsOlt', 'OLT_Fedotovo', 'critical', 'fp-retry')
        self._process(payload)
        result = self._process(payload)

        with db_conn() as c:
            incident = fetchone(c, 'SELECT alerts_count FROM incidents LIMIT 1')
            alerts = fetchall(c, 'SELECT id FROM incident_alerts')
        self.assertEqual(result['deduplicated'], 1)
        self.assertEqual(incident['alerts_count'], 1)
        self.assertEqual(len(alerts), 1)

    def test_timeout_without_radius_needs_attention_only_once(self):
        self._process(self._payload(
            'RadiusMassDisconnectsOlt', 'OLT_Fedotovo', 'critical', 'fp-timeout'))
        old = (datetime.datetime.now() - datetime.timedelta(seconds=172801)).strftime('%Y-%m-%d %H:%M:%S')
        with db_conn() as c:
            execute(c, 'UPDATE incidents SET last_signal_at=?', (old,))

        with patch('incidents._emit_update') as emit:
            incidents._close_expired_incidents()
            incidents._close_expired_incidents()
            emit.assert_called_once()

        row, = incidents.list_incidents()
        self.assertEqual(row['status'], 'active')
        self.assertTrue(row['needs_attention'])
        self.assertIsNone(row['pending'])
        self.assertEqual(row['closed_at'], '')

    def _stale(self, name, total, recovered, parent=0):
        old = '2020-01-01 01:00:00'
        with db_conn() as c:
            iid = execute(c, 'INSERT INTO incidents (dedup_key,olt,status,parent_id,started_at,'
                          'last_signal_at,timeout_sec,sessions_total,sessions_recovered,recovery_pct) '
                          'VALUES (?,?,?,?,?,?,?,?,?,?)',
                          (name, name, 'merged' if parent else 'active', parent, old, old, 60,
                           total, recovered, int(100 * recovered / total) if total else -1))
            executemany(c, 'INSERT INTO incident_sessions (incident_id,skey,login,recovered,stopped_at) '
                           'VALUES (?,?,?,?,?)', [(iid, str(n), f'user{n}', int(n < recovered), old)
                                                 for n in range(total)])
        return iid

    def test_subscriber_search_includes_nested_ports_and_prioritizes_pending(self):
        root = self._stale('RCA', 0, 0)
        olt = self._stale('OLT', 1, 1, root)
        port = self._stale('port', 1, 0, olt)
        self._stale('other', 0, 0)
        row, = incidents.list_incidents(login=' USER0 ')
        self.assertEqual((row['id'], row['login_recovered']), (root, 0))
        detail = incidents.get_incident(root, login='User0')
        session, = detail['sessions']
        self.assertEqual((session['incident_id'], session['recovered']), (port, 0))
        summary = row['subscriber_summary']
        self.assertEqual((summary['count'], summary['pending']), (1, 1))
        self.assertEqual(summary['session']['recovered'], 0)
        self.assertEqual(summary['session']['stopped_at_utc'], session['stopped_at_utc'])
        self.assertFalse(incidents.list_incidents(login='user'))
        self.assertFalse(incidents.list_incidents(login='user0', search='other'))
        self.assertFalse(incidents.list_incidents(login='user0', date_from='2026-01-01'))

    def test_archive_subscriber_timeline_uses_one_session_and_not_incident_closure(self):
        iid = self._stale('OLT', 12, 2)
        with db_conn() as c:
            execute(c, "UPDATE incidents SET status='closed', started_at='2026-12-20 09:00:00', "
                       "closed_at='2026-12-25 16:00:00' WHERE id=?", (iid,))
            execute(c, "UPDATE incident_sessions SET stopped_at='2026-12-20 09:01:00', "
                       "started_at='2026-12-20 09:07:18' WHERE incident_id=? AND login='user1'", (iid,))
        row, = incidents.list_incidents(archive=True, subscriber='USER1')
        self.assertEqual(row['closed_at'], '2026-12-25 16:00:00')
        self.assertEqual(row['login_recovered'], 0)  # user10 and user11 still pending
        summary = row['subscriber_summary']
        self.assertEqual((summary['count'], summary['pending']), (3, 2))
        session = summary['session']
        self.assertEqual((session['login'], session['recovered']), ('user1', 1))
        self.assertEqual(session['started_at'], '2026-12-20 09:07:18')
        detail, = incidents.get_incident(iid, login='user1')['sessions']
        for field in ('stopped_at', 'started_at', 'stopped_at_utc', 'started_at_utc'):
            self.assertEqual(session[field], detail[field])
        broad, = incidents.list_incidents(archive=True, subscriber='user')
        self.assertEqual(broad['subscriber_summary'], {'count': 12, 'pending': 10})
        self.assertNotIn('subscriber_summary', incidents.list_incidents(archive=True)[0])

    def test_subscriber_search_precedes_list_and_card_limits(self):
        first = self._stale('first', 1002, 1002)
        second = self._stale('second', 1002, 1002)
        self._stale('unrelated', 1, 0)
        result = incidents.incident_page(login='user1001', per_page=1, page=2)
        self.assertEqual((result['total'], result['incidents'][0]['id']), (2, first))
        self.assertEqual(result['incidents'][0]['login_recovered'], 1)
        self.assertEqual(result['incidents'][0]['subscriber_summary']['session']['login'], 'user1001')
        session, = incidents.get_incident(second, login='user1001')['sessions']
        self.assertEqual(session['login'], 'user1001')
        self.assertNotIn('login_recovered', incidents.list_incidents()[0])

    def test_expired_partial_stays_open_until_last_start(self):
        iid = self._stale('OLT', 204, 182)
        self.cfg.update(vlogs_url='https://logs.invalid', recovery_full_pct=80)
        with patch('incidents.cfg', return_value=self.cfg), patch('incidents._emit'), \
             patch('incidents.threading.Thread'), patch('olt_driver.get_olt_config', return_value=None), \
             patch('incident_vlogs.fetch_sessions', return_value=[]) as fetch:
            incidents.check_recovery(iid)
            incidents._close_expired_incidents()
            self.assertFalse(incidents._mark_recovered(iid))
            row, = incidents.list_incidents()
            self.assertEqual((row['status'], row['needs_attention'], row['pending']), ('partial', 1, 22))
            self.assertFalse(incidents.list_incidents(True))
            detail = incidents.get_incident(iid, pending_page=1)
            self.assertEqual({s['login'] for s in detail['sessions']}, {f'user{i}' for i in range(182, 204)})
            starts = [dict(skey=str(i), ts='2020-01-02 01:00:00') for i in range(182, 204)]
            fetch.side_effect = lambda *a, **kw: starts if a[3] == 'start' else []
            incidents.check_recovery(iid)
            row, = incidents.list_incidents(True)
            self.assertEqual((row['status'], row['needs_attention'], row['pending']), ('recovered', 0, 0))
            self.assertEqual(row['close_reason'], 'Восстановлено OLT Manager')

    def test_group_timeout_and_manual_close(self):
        parent = self._stale('OLT', 2, 2)
        full = self._stale('port1', 1, 1, parent)
        child = self._stale('port2', 3, 1, parent)
        with db_conn() as c:
            execute(c, 'UPDATE incidents SET timeout_sec=0 WHERE id=?', (parent,))
        with patch('incidents._emit'), patch('incidents.threading.Thread'):
            incidents._rollup(parent)
            incidents._close_expired_incidents()
            self.assertFalse(incidents._mark_recovered(parent))
            row, = incidents.list_incidents()
            self.assertEqual((row['id'], row['needs_attention'], row['pending']), (parent, 1, 2))
            self.assertEqual(incidents.get_incident(parent, pending_page=1)['pending_total'], 2)
            self.assertFalse(incidents.close_incident(parent, 'operator', '  '))
            self.assertTrue(incidents.close_incident(parent, 'operator', 'проверено'))
            self.assertEqual(incidents.get_incident(child)['close_reason'], 'проверено')
            self.assertEqual(incidents.get_incident(full)['status'], 'recovered')
            self.assertFalse(incidents.get_incident(parent)['needs_attention'])
            self.assertFalse(incidents._mark_recovered(parent, by_alert=True))

    def test_pending_pages_and_sort(self):
        large = self._stale('OLT1', 2101, 2000)
        zero = self._stale('OLT2', 2, 0)
        full = self._stale('OLT3', 2, 2)
        with patch('incidents._emit'), patch('incidents.threading.Thread'):
            incidents._close_expired_incidents()
        self.assertEqual(incidents.get_incident(full)['status'], 'recovered')
        rows = incidents.list_incidents(sort='pending', order='asc')
        self.assertEqual([r['id'] for r in rows], [zero, large])
        self.assertTrue(all(r['needs_attention'] for r in rows))
        page1 = incidents.get_incident(large, pending_page=1)
        page2 = incidents.get_incident(large, pending_page=2)
        self.assertEqual((page1['pending_total'], len(page1['sessions']), len(page2['sessions'])), (101, 100, 1))
        self.assertEqual(page2['sessions'][0]['login'], 'user2100')
        filtered = incidents.get_incident(large, session_state='start_only', session_page=2)
        self.assertEqual(filtered['session_counts']['start_only'], 2000)
        self.assertEqual(len(filtered['sessions']), 1000)
        self.assertEqual(filtered['sessions'][0]['login'], 'user1000')
        self.assertEqual(incidents.get_incident(large, session_state='both')['sessions'], [])

    def test_state_filter_runs_after_grouping_duplicate_sessions(self):
        root = self._stale('OLT', 2, 2)
        child = self._stale('port', 2, 0, root)
        with db_conn() as c:
            execute(c, "UPDATE incident_sessions SET onu_up=1 WHERE incident_id=? AND skey='0'", (child,))
        self.assertEqual(incidents.get_incident(root, session_state='start_only')['sessions'], [])
        detail = incidents.get_incident(root, session_state='mixed')
        self.assertEqual(detail['session_counts'], dict(all=2, pending=2, none=1, onu_only=0, start_only=0, both=0, mixed=1))
        self.assertEqual([s['login'] for s in detail['sessions']], ['user0'])


if __name__ == '__main__':
    unittest.main()
