import datetime
import unittest
from unittest.mock import patch

import incidents
from db import db_conn, execute, fetchall, fetchone, init_db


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
        self.assertEqual(row['close_reason'], 'Alertmanager recovery')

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

    def test_timeout_closes_stale_incident(self):
        self._process(self._payload(
            'RadiusMassDisconnectsOlt', 'OLT_Fedotovo', 'critical', 'fp-timeout'))
        old = (datetime.datetime.now() - datetime.timedelta(seconds=172801)).strftime('%Y-%m-%d %H:%M:%S')
        with db_conn() as c:
            execute(c, 'UPDATE incidents SET last_signal_at=?', (old,))

        incidents._close_expired_incidents()

        with db_conn() as c:
            row = fetchone(c, 'SELECT status, close_reason FROM incidents LIMIT 1')
        self.assertEqual(row['status'], 'closed')
        self.assertEqual(row['close_reason'], 'Истёк timeout Alertmanager')


if __name__ == '__main__':
    unittest.main()
