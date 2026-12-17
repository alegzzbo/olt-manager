import tests  # noqa: F401  (герметичная среда: tests/__init__.py)

import asyncio
import os
import secrets
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import olt_rpc.diag_extra as olt_rpc_diag_extra
import olt_rpc.diagnostics as olt_rpc_diagnostics
from connection_manager import OltUnreachable
from olt_rpc.adapter import (
    OltReadOnlyRpcAdapter,
    OltRpcNotFound,
    OltRpcOltUnreachable,
    OltRpcUnavailable,
)
from olt_rpc.client import RpcError
from olt_rpc.server import ALLOWED_METHODS, RpcServer


def _make_app():
    import app as appmod
    with patch.dict(os.environ, {}, clear=False), \
         patch('app._do_background_init'), patch('app.threading.Thread'):
        return appmod.create_app()


class DiagRpcDomainErrorTests(unittest.TestCase):
    """Ensure OLT-level errors (missing ONU, dead OLT) are not masked as service outages."""

    def test_adapter_maps_typed_olt_errors_without_marking_service_unavailable(self):
        with patch('olt_rpc.adapter.RpcClient.call',
                   side_effect=RpcError('olt_not_found', 'OLT: %Error 60403: No matched ONU')):
            adapter = OltReadOnlyRpcAdapter(token='t' * 40)
            with self.assertRaisesRegex(OltRpcNotFound, '60403'):
                adapter._call('diagnostics.onu_aggregate', {'olt': 'OLT1', 'onu': 'gpon-onu_1/1/1:99'})

        with patch('olt_rpc.adapter.RpcClient.call',
                   side_effect=RpcError('olt_unreachable', 'OLT 192.0.2.9 недоступна: dead')):
            adapter = OltReadOnlyRpcAdapter(token='t' * 40)
            with self.assertRaisesRegex(OltRpcOltUnreachable, 'недоступна'):
                adapter._call('diagnostics.onu_aggregate', {'olt': 'OLT1', 'onu': 'gpon-onu_1/1/1:99'})

        with patch('olt_rpc.adapter.RpcClient.call',
                   side_effect=RpcError('not_found', 'RPC method unavailable')):
            adapter = OltReadOnlyRpcAdapter(token='t' * 40)
            with self.assertRaises(OltRpcUnavailable):
                adapter._call('diagnostics.onu_aggregate', {})

    @unittest.skipUnless(hasattr(asyncio, "start_unix_server"), "AF_UNIX server requires POSIX")
    def test_missing_onu_over_real_rpc_socket_returns_404_across_diag_and_v1(self):
        token = secrets.token_hex(24)
        with tempfile.TemporaryDirectory(prefix='olt_diag_err_') as tmpdir:
            sock_path = str(Path(tmpdir) / 'rpc.sock')
            ready = threading.Event()
            stop_box: dict = {}

            async def _ping(_params):
                return {'status': 'ok'}

            handlers = {m: _ping for m in ALLOWED_METHODS}
            handlers['diagnostics.detail'] = olt_rpc_diagnostics.detail
            handlers['diagnostics.onu_aggregate'] = olt_rpc_diag_extra.onu_aggregate

            def run_server():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                srv = RpcServer(sock_path, token, handlers)
                stop_ev = asyncio.Event()
                stop_box['loop'] = loop
                stop_box['stop'] = stop_ev
                loop.run_until_complete(srv.start())
                ready.set()
                try:
                    loop.run_until_complete(stop_ev.wait())
                finally:
                    loop.run_until_complete(srv.close())
                    loop.close()

            th = threading.Thread(target=run_server, daemon=True)
            th.start()
            self.assertTrue(ready.wait(timeout=5.0))
            try:
                fake_cfg = {'name': 'OLT-1', 'host': '192.0.2.10', 'vendor': 'zte',
                            'prompt': '#', 'cmds': {'detail_info': 'sh gpon onu detail-info {onu}',
                                                    'eth_interfaces': 'sh gpon remote-onu interface eth {onu}'}}

                def fake_olt_run(_name, commands, *_a, **_kw):
                    cmd_str = commands[0][0]
                    if 'detail-info' in cmd_str:
                        return ['%Error 60403: No matched ONU']
                    return ['%Error 60403: No matched ONU']

                env = {
                    'OLT_CONNECTION_OWNER': 'service',
                    'OLT_CONNECTION_PROCESS': 'flask',
                    'OLT_RPC_SOCKET': sock_path,
                    'OLT_RPC_TOKEN': token,
                }
                with patch.dict(os.environ, env, clear=False), \
                     patch('auth.load_users', return_value={'adm': {'role': 'admin', 'password': '', 'prefs': {}}}), \
                     patch('routes.api_v1.load_settings', return_value={'api_keys': [{'key': 'k1', 'role': 'admin'}]}), \
                     patch('olt_driver.get_olt_config', return_value=fake_cfg), \
                     patch('olt_driver.olt_run', side_effect=fake_olt_run):
                    flask_app = _make_app()
                    client = flask_app.test_client()
                    with client.session_transaction() as sess:
                        sess['user'] = 'adm'
                        sess['role'] = 'admin'

                    ajax = {'X-Requested-With': 'XMLHttpRequest'}
                    r_diag = client.post('/api/diag/onu',
                                         json={'olt': 'OLT-1', 'onu_addr': 'gpon-onu_1/1/1:99'},
                                         headers=ajax)
                    self.assertEqual(r_diag.status_code, 404)
                    self.assertIn('60403', r_diag.json['error'])
                    self.assertNotIn('unavailable', r_diag.json['error'].lower())

                    r_card = client.post('/api/diag/card/info',
                                         json={'olt': 'OLT-1', 'onu_addr': 'gpon-onu_1/1/1:99'},
                                         headers=ajax)
                    self.assertEqual(r_card.status_code, 404)
                    self.assertIn('60403', r_card.json['error'])

                    r_v1 = client.get('/api/v1/onu/OLT-1/gpon-onu_1/1/1:99',
                                      headers={'X-API-Key': 'k1'})
                    self.assertEqual(r_v1.status_code, 404)
                    self.assertIn('60403', r_v1.json['error'])

                # Verify unreachable OLT returns real OLT message (503), not service outage
                with patch.dict(os.environ, env, clear=False), \
                     patch('auth.load_users', return_value={'adm': {'role': 'admin', 'password': '', 'prefs': {}}}), \
                     patch('olt_driver.get_olt_config', return_value=fake_cfg), \
                     patch('olt_driver.olt_run', side_effect=OltUnreachable('OLT 192.0.2.10 недоступна: dead')):
                    r_dead = client.post('/api/diag/onu',
                                         json={'olt': 'OLT-1', 'onu_addr': 'gpon-onu_1/1/1:1'},
                                         headers=ajax)
                    self.assertEqual(r_dead.status_code, 503)
                    self.assertIn('недоступна', r_dead.json['error'])
                    self.assertNotIn('Connection Service', r_dead.json['error'])

                # Verify genuine unexpected RPC internal error STILL fails closed with service unavailable
                with patch.dict(os.environ, env, clear=False), \
                     patch('auth.load_users', return_value={'adm': {'role': 'admin', 'password': '', 'prefs': {}}}), \
                     patch('olt_driver.get_olt_config', return_value=fake_cfg), \
                     patch('olt_driver.olt_run', side_effect=fake_olt_run), \
                     patch('olt_rpc.diagnostics._detail_sync', side_effect=RuntimeError('unexpected bug')):
                    r_internal = client.post('/api/diag/onu',
                                             json={'olt': 'OLT-1', 'onu_addr': 'gpon-onu_1/1/1:1'},
                                             headers=ajax)
                    self.assertEqual(r_internal.status_code, 503)
                    self.assertIn('OLT Connection Service is unavailable', r_internal.json['error'])
            finally:
                stop_box['loop'].call_soon_threadsafe(stop_box['stop'].set)
                th.join(timeout=5.0)
