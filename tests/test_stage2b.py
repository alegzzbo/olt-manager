import unittest
from unittest.mock import Mock
from uncfg_events import UncfgEvents
from socket_access import clients, revoke_user


class UncfgEventTests(unittest.TestCase):
    def test_baseline_new_repeat_and_return(self):
        events = UncfgEvents()
        rows = [{'sn': 'abc'}]
        events.update('host', rows)
        self.assertEqual(rows[0]['event_id'], '')
        rows = [{'sn': 'ABC'}, {'sn': 'def'}]
        events.update('host', rows)
        self.assertEqual(rows[0]['event_id'], '')
        first = rows[1]['event_id']
        self.assertTrue(first)
        # Failed scans never call update; next successful scan retains ID.
        events.update('host', rows)
        self.assertEqual(rows[1]['event_id'], first)
        events.update('host', [])
        events.update('host', rows)
        self.assertNotEqual(rows[1]['event_id'], first)

    def test_duplicates_and_removed_hosts(self):
        events = UncfgEvents()
        events.update('host', [])
        rows = [{'sn': 'abc'}, {'sn': 'ABC'}]
        events.update('host', rows)
        self.assertEqual(rows[0]['event_id'], rows[1]['event_id'])
        events.retain(set())
        events.update('host', rows)
        self.assertEqual(rows[0]['event_id'], '')


class SocketRevocationTests(unittest.TestCase):
    def test_revoke_only_target(self):
        clients.update({'a': 'alice', 'b': 'bob', 'c': 'alice'})
        self.addCleanup(clients.clear)
        sio = Mock()
        revoke_user(sio, 'alice')
        self.assertEqual(clients, {'b': 'bob'})
        self.assertEqual(sio.server.disconnect.call_count, 2)
