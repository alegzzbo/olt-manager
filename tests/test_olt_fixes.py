import tests  # noqa: F401  (герметичная среда: tests/__init__.py)
import asyncio
import importlib.machinery
import importlib.util
import os
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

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
from connection_manager import (
    ConnectionManager,
    OltPool,
    OltSession,
    OltUnreachable,
    _down_hosts,
    _mark_down,
    _mark_up,
    _probe_tcp,
    host_is_down,
)
from parsers import OltOutputError
from routes.api_v1 import api_v1
from routes.diag import diag_bp


class ConnectionManagerFixTests(unittest.TestCase):
    def tearDown(self):
        _down_hosts.clear()

    def test_host_is_down_distinguishes_tcp_and_telnet_login_failures(self):
        host = '192.0.2.50'
        _mark_down(host, 'не удалось войти по telnet', tcp=False)
        self.assertEqual(host_is_down(host), 'не удалось войти по telnet')
        self.assertIsNone(host_is_down(host, tcp_only=True))

        _mark_down(host, 'нет ответа за 3с (TCP/23)', tcp=True)
        self.assertEqual(host_is_down(host, tcp_only=True), 'нет ответа за 3с (TCP/23)')
        _mark_up(host)
        self.assertIsNone(host_is_down(host))

    def test_probe_tcp_waits_for_writer_close(self):
        writer = Mock()
        writer.close = Mock()
        writer.wait_closed = AsyncMock()

        async def run():
            with patch('connection_manager.asyncio.open_connection', AsyncMock(return_value=(Mock(), writer))):
                err = await _probe_tcp('192.0.2.51', timeout=1.0)
            self.assertIsNone(err)

        asyncio.run(run())
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()

    def test_soft_exit_writes_directly_and_falls_back_to_graceful_close(self):
        async def run():
            sess = OltSession('192.0.2.52', 'u', 'p', 'Username:', 'Password:', '#', 'terminal length 0')
            sess.connected = True
            sess.writer = Mock()
            sess.writer.write = Mock()
            sess.writer.drain = AsyncMock()
            sess.send = AsyncMock()
            sess._read_until = AsyncMock(return_value='OLT#')
            sess.graceful_close = AsyncMock()
            with patch.object(sess, '_is_socket_alive', return_value=True):
                await sess.soft_exit('#')
            sess.writer.write.assert_called_once_with(b'end\r\n')
            sess._read_until.assert_awaited_once_with('#', 3)
            sess.send.assert_not_awaited()
            sess.graceful_close.assert_not_awaited()
            self.assertGreater(sess._last_used, 0.0)

            sess_hw = OltSession('192.0.2.53', 'u', 'p', 'Username:', 'Password:', '>', 'scroll 512')
            sess_hw.connected = True
            sess_hw.writer = Mock()
            sess_hw.writer.write = Mock()
            sess_hw.writer.drain = AsyncMock()
            sess_hw._read_until = AsyncMock(side_effect=TimeoutError('prompt timeout'))
            sess_hw.graceful_close = AsyncMock()
            with patch.object(sess_hw, '_is_socket_alive', return_value=True):
                await sess_hw.soft_exit('>')
            sess_hw.writer.write.assert_called_once_with(b'return\r\n')
            sess_hw.graceful_close.assert_awaited_once()

            sess_dead = OltSession('192.0.2.55', 'u', 'p', 'Username:', 'Password:', '#', 'terminal length 0')
            sess_dead.connected = True
            sess_dead.writer = None
            sess_dead.graceful_close = AsyncMock()
            await sess_dead.soft_exit('#')
            sess_dead.graceful_close.assert_awaited_once()

        asyncio.run(run())

    def test_run_commands_calls_soft_exit_on_output_error_and_graceful_close_on_timeout(self):
        async def run():
            with patch('connection_manager._get_olt_pool_size', return_value=1):
                pool = OltPool('192.0.2.54', 'u', 'p', 'Username:', 'Password:', '#', 'terminal length 0')
            sess = pool.sessions[0]
            sess.connected = True
            sess.soft_exit = AsyncMock()
            sess.graceful_close = AsyncMock()

            sess.send = AsyncMock(return_value='%Error 20101: Invalid input')
            with self.assertRaises(OltOutputError):
                await pool.run_commands([('conf t', '(config)#')], '#', 10, checked=True)
            sess.soft_exit.assert_awaited_once_with('#')
            sess.graceful_close.assert_not_awaited()

            sess.soft_exit.reset_mock()
            sess.send = AsyncMock(side_effect=TimeoutError('timeout'))
            with self.assertRaises(TimeoutError):
                await pool.run_commands([('write', '#')], '#', 10, checked=True)
            sess.soft_exit.assert_not_awaited()
            sess.graceful_close.assert_awaited_once()

        asyncio.run(run())

    def test_health_apply_handles_multiple_targets_on_same_ip_and_respects_notify_health(self):
        cm = ConnectionManager.__new__(ConnectionManager)
        cm._health = {}
        cm._pool_locks = {}
        cm._schedule_restore = Mock()
        bras = Mock()
        bras.connected = True
        bras.disconnect = AsyncMock()
        pool = Mock()
        pool.stop = AsyncMock()
        cm._bras = {'BRAS1': bras}
        cm._olt_pools = {'192.0.2.60': pool}
        alerts = []
        cm._health_alert = alerts.append

        targets = [
            {'kind': 'olt', 'name': 'OLT1', 'host': '192.0.2.60'},
            {'kind': 'bras', 'name': 'BRAS1', 'host': '192.0.2.60'},
        ]

        async def run():
            await cm._health_apply('192.0.2.60', targets, 'timeout')
            self.assertEqual(alerts, [])
            await cm._health_apply('192.0.2.60', targets, 'timeout')
            self.assertTrue(cm._health['192.0.2.60']['dead'])
            self.assertIn('olt OLT1 + bras BRAS1', alerts[-1])
            self.assertEqual(host_is_down('192.0.2.60', tcp_only=True), 'dead: timeout')
            bras.disconnect.assert_awaited_once()
            pool.stop.assert_awaited_once()
            self.assertNotIn('192.0.2.60', cm._olt_pools)
            cm._schedule_restore.assert_not_called()

            await cm._health_apply('192.0.2.60', targets, None)
            self.assertFalse(cm._health['192.0.2.60']['dead'])
            self.assertIn('восстановлен', alerts[-1])
            self.assertIsNone(host_is_down('192.0.2.60'))
            cm._schedule_restore.assert_called_once_with('192.0.2.60')

        asyncio.run(run())

        cm_real = ConnectionManager.__new__(ConnectionManager)
        sent = []

        class ImmediateLoop:
            def run_in_executor(self, _exec, fn):
                fn()

        cm_real._loop = ImmediateLoop()
        with (
            patch('incidents.load_settings', return_value={}),
            patch('incidents._send', side_effect=sent.append),
        ):
            cm_real._health_alert('suppressed by default')
        self.assertEqual(sent, [])

        with (
            patch('incidents.load_settings', return_value={'incidents': {'notify_health': 1}}),
            patch('incidents._send', side_effect=sent.append),
        ):
            cm_real._health_alert('allowed when enabled')
        self.assertEqual(sent, ['allowed when enabled'])

    def test_uncfg_trusts_empty_snmp_for_c320_and_falls_back_on_error(self):
        async def run():
            cm = ConnectionManager.__new__(ConnectionManager)
            cm._rogue = {}
            cm._rogue_lock = __import__('threading').Lock()
            cm._sio = None
            cm._olt_run_async = AsyncMock(return_value=[''])
            task = {
                'name': 'OLT-C320', 'host': '192.0.2.60', 'community': 'public',
                'vendor': 'zte', 'username': 'u', 'password': 'p', 'prompt': '#',
                'username_prompt': 'Username:', 'password_prompt': 'Password:',
                'uncfg_cmd': 'sh pon onu uncfg',
            }

            with patch('db.load_settings', return_value={'onu_model_map': []}), \
                 patch('connection_manager._uncfg_cache_save'), \
                 patch('snmp.get_uncfg_onus_snmp', AsyncMock(return_value=[])):
                await cm._uncfg_tasks_async([task])
            cm._olt_run_async.assert_not_awaited()
            self.assertEqual(cm.get_rogue()['OLT-C320']['source'], 'snmp')
            self.assertEqual(cm.get_rogue()['OLT-C320']['rogues'], [])

            cm._olt_run_async = AsyncMock(return_value=[
                'gpon-olt_1/1/1      F660       ZTEGC1111111       1234567890'
            ])
            with patch('db.load_settings', return_value={'onu_model_map': []}), \
                 patch('connection_manager._uncfg_cache_save'), \
                 patch('snmp.get_uncfg_onus_snmp', AsyncMock(side_effect=TimeoutError('snmp timeout'))):
                await cm._uncfg_tasks_async([task])
            cm._olt_run_async.assert_awaited_once()
            self.assertEqual(cm.get_rogue()['OLT-C320']['source'], 'telnet')
            self.assertEqual(len(cm.get_rogue()['OLT-C320']['rogues']), 1)

        asyncio.run(run())


class DiagAndApiActionTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = 'test'
        app.register_blueprint(diag_bp)
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess['user'] = 'tester'
        self.headers = {'X-API-Key': 'test'}
        self.cfg = {
            'name': 'OLT1',
            'host': '192.0.2.70',
            'vendor': 'zte',
            'prompt': '#',
            'community': '',
            'cmds': {'conf_t': 'conf t', 'write': 'write', 'signal': 'sh pon power attenuation {onu}'},
        }
        self.enterContext(patch('routes.api_v1._resolve_api_key', return_value={'role': 'admin'}))
        self.enterContext(patch('routes.diag.get_olt_config', return_value=self.cfg))
        self.enterContext(patch('olt_driver.get_olt_config', return_value=self.cfg))
        self.logger_audit = self.enterContext(patch('logger.audit'))
        self.diag_audit = self.enterContext(patch('routes.diag.audit'))

    def tearDown(self):
        _down_hosts.clear()

    def test_fast_fail_allows_snmp_on_telnet_login_error_and_blocks_tcp_down(self):
        _mark_down(self.cfg['host'], 'не удалось войти по telnet', tcp=False)
        with patch('routes.diag.olt_run', return_value=['']):
            resp = self.client.post('/api/diag/signal_poll', json={
                'olt': 'OLT1', 'onu_addr': 'gpon-onu_1/1/1:1',
            })
        self.assertEqual(resp.status_code, 200)

        _mark_down(self.cfg['host'], 'нет ответа за 3с (TCP/23)', tcp=True)
        resp_json = self.client.post('/api/diag/signal_poll', json={
            'olt': 'OLT1', 'onu_addr': 'gpon-onu_1/1/1:1',
        })
        self.assertEqual(resp_json.status_code, 503)

        resp_form = self.client.post('/api/diag/signal_poll', data={'olt': 'OLT1'})
        self.assertEqual(resp_form.status_code, 503)

    def test_delete_rejects_ambiguous_targets_before_transport(self):
        for owner in ('flask', 'service'):
            with (patch.dict(os.environ, OLT_CONNECTION_OWNER=owner),
                  patch('routes.diag.olt_run_write') as write,
                  patch('snmp.deleted_sn_note') as note,
                  patch('olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_delete') as rpc):
                for flag, ids in [('false', [1]), (1, []), (True, [1]), (False, []),
                                  (False, '12'), (False, [1, '1']), (False, [True]),
                                  (False, [1.5]), (False, [0]), (False, [129]),
                                  (False, list(range(1, 66)))]:
                    with self.subTest(owner=owner, flag=flag, ids=ids):
                        r = self.client.post('/api/diag/port_delete_onu', json={
                            'olt': 'OLT1', 'olt_port': 'gpon-olt_1/1/1',
                            'clear_all': flag, 'onu_nums': ids})
                        self.assertEqual(r.status_code, 400)
                write.assert_not_called()
                note.assert_not_called()
                rpc.assert_not_called()

    def test_local_delete_reads_serials_before_write_and_audits_them(self):
        calls = []
        with (patch('snmp.deleted_sn_note', side_effect=lambda *a: calls.append('sn') or ' sns=5:TEST'),
              patch('routes.diag.olt_run_write', side_effect=lambda *a, **k: calls.append('write') or ['OK'])):
            r = self.client.post('/api/diag/port_delete_onu', json={
                'olt': 'OLT1', 'olt_port': 'gpon-olt_1/1/1', 'onu_nums': [5]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(calls, ['sn', 'write'])
        self.assertIn('sns=5:TEST', self.diag_audit.call_args.args[-1])

    def test_service_owner_delete_never_reads_snmp_in_flask(self):
        from olt_service.ownership import OltOwnershipError
        import snmp
        with patch.dict(os.environ, OLT_CONNECTION_OWNER='service', OLT_RPC_ROUTING='0',
                        OLT_RPC_TOKEN='t' * 32):
            with self.assertRaises(OltOwnershipError):
                snmp.deleted_sn_note(self.cfg, 'gpon-olt_1/1/1', [1])
            with (patch('routes.diag.olt_run_write') as write,
                  patch('snmp.deleted_sn_note') as note,
                  patch('olt_rpc.adapter.OltReadOnlyRpcAdapter.onu_delete',
                        side_effect=[{'state':'completed', 'deleted':[1]}, TimeoutError()]) as rpc):
                for status in (200, 503):
                    r = self.client.post('/api/diag/port_delete_onu', json={
                        'olt':'OLT1', 'olt_port':'gpon-olt_1/1/1', 'onu_nums':[1]})
                    self.assertEqual(r.status_code, status)
                self.assertEqual(rpc.call_count, 2)
                note.assert_not_called()
                write.assert_not_called()

    def test_port_delete_onu_checked_errors_and_unreachable(self):
        with patch('routes.diag.olt_run_write', return_value=['ERROR: timeout']) as wr:
            resp = self.client.post('/api/diag/port_delete_onu', json={
                'olt': 'OLT1', 'olt_port': 'gpon-olt_1/1/1', 'onu_nums': [1],
            })
        self.assertEqual(resp.status_code, 502)
        self.assertTrue(wr.call_args.kwargs['checked'])
        self.logger_audit.assert_not_called()

        with patch('routes.diag.olt_run_write', side_effect=OltUnreachable('OLT1 down')):
            resp_unreach = self.client.post('/api/diag/port_delete_onu', json={
                'olt': 'OLT1', 'olt_port': 'gpon-olt_1/1/1', 'onu_nums': [1],
            })
        self.assertEqual(resp_unreach.status_code, 503)

    def test_flap_always_unlocks_when_lock_fails(self):
        with (
            patch('time.sleep'),
            patch('routes.diag.olt_run_write', side_effect=[
                OltOutputError('%Error lock failed'),
                [''],
            ]) as wr,
        ):
            resp = self.client.post('/api/diag/port_action', json={
                'olt': 'OLT1', 'action': 'flap',
                'onu_addr': 'gpon-onu_1/1/1:2', 'ports': ['1', '2'],
            })
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(wr.call_count, 2)
        self.assertTrue(all(call.kwargs['checked'] for call in wr.call_args_list))
        self.assertIn('state unlock', ' '.join(c[0] for c in wr.call_args_list[1].args[1]))
        self.assertIn('error:', self.diag_audit.call_args.kwargs['result'])

        with patch('routes.diag.olt_run_write', side_effect=OltUnreachable('OLT1 down')):
            resp_unreach = self.client.post('/api/diag/port_action', json={
                'olt': 'OLT1', 'action': 'enable', 'onu_addr': 'gpon-onu_1/1/1:2',
            })
        self.assertEqual(resp_unreach.status_code, 503)

    def test_flap_lock_and_unlock_modes_legacy(self):
        with (
            patch('time.sleep') as sleep,
            patch('routes.diag.olt_run_write', return_value=['locked']) as wr,
        ):
            resp = self.client.post('/api/diag/port_action', json={
                'olt': 'OLT1', 'action': 'flap',
                'onu_addr': 'gpon-onu_1/1/1:2', 'ports': ['1', '2'],
                'mode': 'lock',
            })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(wr.call_count, 1)
        cmds_text = ' '.join(c[0] for c in wr.call_args.args[1])
        self.assertIn('state lock', cmds_text)
        self.assertNotIn('state unlock', cmds_text)
        sleep.assert_not_called()
        self.assertEqual(self.diag_audit.call_args.args[1], 'port_action:eth_lock')

        with (
            patch('time.sleep') as sleep,
            patch('routes.diag.olt_run_write', side_effect=OltOutputError('%Error lock failed')) as wr,
        ):
            resp_fail = self.client.post('/api/diag/port_action', json={
                'olt': 'OLT1', 'action': 'flap',
                'onu_addr': 'gpon-onu_1/1/1:2', 'ports': ['1'],
                'mode': 'lock',
            })
        self.assertEqual(resp_fail.status_code, 502)
        self.assertEqual(wr.call_count, 1)
        sleep.assert_not_called()

        with (
            patch('time.sleep') as sleep,
            patch('routes.diag.olt_run_write', return_value=['unlocked']) as wr,
        ):
            resp_up = self.client.post('/api/diag/port_action', json={
                'olt': 'OLT1', 'action': 'flap',
                'onu_addr': 'gpon-onu_1/1/1:2', 'ports': ['2'],
                'mode': 'unlock',
            })
        self.assertEqual(resp_up.status_code, 200)
        self.assertEqual(wr.call_count, 1)
        cmds_text = ' '.join(c[0] for c in wr.call_args.args[1])
        self.assertIn('state unlock', cmds_text)
        self.assertNotIn('state lock', cmds_text)
        sleep.assert_not_called()
        self.assertEqual(self.diag_audit.call_args.args[1], 'port_action:eth_unlock')

        with (
            patch('time.sleep') as sleep,
            patch('routes.diag.olt_run_write', side_effect=OltOutputError('%Error unlock failed')) as wr,
        ):
            resp_up_fail = self.client.post('/api/diag/port_action', json={
                'olt': 'OLT1', 'action': 'flap',
                'onu_addr': 'gpon-onu_1/1/1:2', 'ports': ['2'],
                'mode': 'unlock',
            })
        self.assertEqual(resp_up_fail.status_code, 502)
        self.assertEqual(wr.call_count, 1)
        sleep.assert_not_called()

    def test_v1_onu_and_port_actions_checked_and_preserve_503(self):
        for url, payload in (
            ('/api/v1/onu/OLT1/gpon-onu_1%2F1%2F1:1/action', {'action': 'reboot'}),
            ('/api/v1/port/OLT1/action', {'port': 'gpon-olt_1/1/1', 'action': 'enable'}),
        ):
            with self.subTest(url=url):
                with patch('olt_driver.olt_run_write', side_effect=OltOutputError('%Error bad')) as wr:
                    r_cli = self.client.post(url, json=payload, headers=self.headers)
                self.assertEqual(r_cli.status_code, 502)
                self.assertTrue(wr.call_args.kwargs['checked'])

                with patch('olt_driver.olt_run_write', return_value=['ERROR: broken']):
                    r_err = self.client.post(url, json=payload, headers=self.headers)
                self.assertEqual(r_err.status_code, 502)

                with patch('olt_driver.olt_run_write', side_effect=OltUnreachable('OLT down')):
                    r_down = self.client.post(url, json=payload, headers=self.headers)
                self.assertEqual(r_down.status_code, 503)

                with patch('olt_driver.olt_run_write', return_value=['ok']):
                    r_ok = self.client.post(url, json=payload, headers=self.headers)
                self.assertEqual(r_ok.status_code, 200)
                self.assertTrue(r_ok.json['ok'])


class Package2ReliabilityTests(unittest.TestCase):
    def test_copy_clean_line_preserves_single_word_cli_commands(self):
        from routes.copy_onu import _clean_line, _parse_interface_lines
        for kw in ('shutdown', 'disable', 'enable', 'end'):
            self.assertEqual(_clean_line(f'  {kw}  '), kw)
        self.assertIsNone(_clean_line('OLT_Name#'))
        self.assertIsNone(_clean_line('OLT(config)#'))
        raw = 'interface gpon-onu_1/1/1:1\n  shutdown\n  description test\nend\n  extra_ignored\n'
        self.assertEqual(_parse_interface_lines(raw, 'gpon-onu_1/1/1:1'), ['shutdown', 'description test'])

    def test_bras_read_until_requires_prompt_at_end(self):
        import asyncio
        from connection_manager import BrasClient

        class _Reader:
            def __init__(self, chunks):
                self._chunks = list(chunks)
            async def read(self, _n):
                return self._chunks.pop(0) if self._chunks else ''

        client = BrasClient('192.0.2.1', 'u', 'p', 'BRAS1')
        client.reader = _Reader(['user #1 description\n', 'next line\nBRAS1#'])
        out = asyncio.run(client._read_until('#', timeout=5))
        self.assertIn('next line', out)
        self.assertTrue(out.endswith('BRAS1#'))

    def test_event_bridge_recreates_group_on_nogroup(self):
        from olt_event_bridge import EventBridge

        class _Redis:
            def __init__(self):
                self.created = 0
                self.calls = 0
            def xgroup_create(self, *a, **kw):
                self.created += 1
            def xautoclaim(self, *a, **kw):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("NOGROUP No such key 'olt:events:v1'")
                bridge.stop()
                return ('0-0', [])
            def xreadgroup(self, *a, **kw):
                return []

        r = _Redis()
        bridge = EventBridge(r, object())
        bridge.run_forever()
        self.assertEqual(r.created, 2)


if __name__ == '__main__':
    unittest.main()
