import tests  # noqa: F401  (герметичная среда: tests/__init__.py)
import asyncio
import io
import json
import runpy
import sqlite3
import sys
import threading
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, Mock, patch

from flask import Flask

if 'config' not in sys.modules:
    try:
        import config  # noqa: F401
    except ModuleNotFoundError as exc:
        if exc.name != 'config':
            raise
        config = ModuleType('config')
        config.__dict__.update(runpy.run_path(str(Path(__file__).parents[1] / 'config.py.example')))
        sys.modules['config'] = config

from routes.address import _telegram_import_lock, address_bp
from routes.copy_onu import _apply_vlan_rules, copy_bp
from telegram_parser import _clean_address, save_address_book


class CopyVlanTests(unittest.TestCase):
    rules = [
        {'from_vlan': '100', 'to_vlan': '200'},
        {'from_vlan': '200', 'to_vlan': '300'},
    ]

    def test_remaps_only_original_vlan_fields(self):
        lines = [
            'service-port 100 vport 100 user-vlan 100 vlan 200',
            'service INET gemport 100 cos 0 vlan 100',
            'service-port 1 user-vlan untagged vlan 100',
            'vlan port eth_0/1 vlan 100, 200, 300-350',
            'vlan port eth_0/1 mode hybrid def-vlan 200',
            'onu-vlan ethuni eth_0/1 up-pri 0 up-vlan 100',
            'description vlan 100',
        ]
        self.assertEqual(_apply_vlan_rules(lines, self.rules), [
            'service-port 100 vport 100 user-vlan 200 vlan 300',
            'service INET gemport 100 cos 0 vlan 200',
            'service-port 1 user-vlan untagged vlan 200',
            'vlan port eth_0/1 vlan 200, 300, 300-350',
            'vlan port eth_0/1 mode hybrid def-vlan 300',
            'onu-vlan ethuni eth_0/1 up-pri 0 up-vlan 200',
            'description vlan 100',
        ])

    def test_preview_uses_vlan_rules(self):
        client = _authenticated_client(copy_bp)
        response = client.post('/api/copy/generate', json={
            'target_port': 'gpon-olt_1/1/1',
            'onus': [{'sn': 'ZTEGC1234567', 'pon_mng_lines': ['service INET gemport 100 vlan 100']}],
            'vlan_rules': self.rules,
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('service INET gemport 100 vlan 200', response.json['commands'])

    def test_c620_preview_keeps_vport_and_untagged(self):
        client = _authenticated_client(copy_bp)
        config = {'vendor': 'zte_c620', 'prompt': '#', 'cmds': {'write': 'write'}}
        with patch('routes.copy_onu.get_olt_config', return_value=config):
            response = client.post('/api/copy/generate', json={
                'olt': 'C620',
                'target_port': 'gpon-olt_1/1/1',
                'onus': [{'sn': 'ZTEGC1234567', 'type': 'F660',
                          'vport_lines': ['service-port 1 user-vlan untagged vlan 100']}],
                'vlan_rules': self.rules,
            })
        self.assertEqual(response.status_code, 200)
        self.assertIn('interface vport-1/1/1.1:1', response.json['commands'])
        self.assertIn('service-port 1 user-vlan untagged vlan 200', response.json['commands'])

    def test_vlan_check_uses_original_configs_and_effective_rules(self):
        client = _authenticated_client(copy_bp)
        configs = [
            {'sn': 'RULE', 'vport_lines': ['service-port 12 user-vlan untagged vlan 100']},
            {'sn': 'UNCHANGED', 'vport_lines': ['service-port 12 user-vlan untagged vlan 150']},
            {'sn': 'EDITED', 'pon_mng_lines': ['service INET gemport 1 vlan 350']},
            {'sn': 'UNKNOWN', 'interface_lines': ['description vlan 100']},
            {'sn': 'SWAPPED', 'vport_lines': ['service-port 1 user-vlan 350 vlan 450']},
        ]
        originals = [*configs[:2], {'pon_mng_lines': ['service INET gemport 1 vlan 150']}, *configs[3:]]
        rules = [*self.rules, {'from_vlan': '350', 'to_vlan': '450'}, {'from_vlan': '450', 'to_vlan': '350'}]
        with patch('routes.copy_onu.get_olt_config', return_value={'vendor': 'zte_c620'}):
            response = client.post('/api/copy/generate', json={
                'olt': 'C620', 'target_port': 'gpon-olt_1/1/1', 'onus': configs,
                'original_vlan_configs': originals, 'vlan_rules': rules,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['unchanged_vlan_onus'], ['UNCHANGED', 'UNKNOWN'])

    def test_write_sends_the_same_mapped_vlan_as_preview(self):
        client = _authenticated_client(copy_bp)
        config = {'host': 'olt.test', 'vendor': 'zte_c620', 'name': 'C620',
                  'prompt': '#', 'cmds': {'write': 'write'}}
        payload = {
            'olt': 'C620', 'target_port': 'gpon-olt_1/1/1', 'vlan_rules': self.rules,
            'onus': [{'sn': 'ZTEGC1234567', 'type': 'F660',
                      'interface_lines': ['description Test'],
                      'pon_mng_lines': ['service 1 gemport 1 vlan 100'],
                      'vport_lines': ['service-port 100 user-vlan untagged vlan 100']}],
        }
        with (
            patch('routes.copy_onu.get_olt_config', return_value=config),
            patch('routes.copy_onu.olt_run', side_effect=make_olt_run(self)),
            patch('routes.copy_onu.olt_run_write') as write,
            patch('connection_manager.cm._submit_bg', side_effect=lambda fn: asyncio.run(fn())),
            patch('routes.copy_onu.db_conn', return_value=nullcontext(None)),
            patch('routes.copy_onu.execute') as insert,
            patch('routes.copy_onu.audit'),
        ):
            preview = client.post('/api/copy/generate', json=payload)
            response = client.post('/api/copy/write', json=payload)
        self.assertEqual(response.status_code, 200)
        expected = 'service-port 100 user-vlan untagged vlan 200'
        self.assertIn(expected, preview.json['commands'])
        sent = [cmd for call in write.call_args_list for cmd, _ in call.args[1]]
        self.assertIn(expected, sent)
        self.assertEqual(write.call_count, 3)  # registration, one ONU, save
        middle = [cmd for cmd, _ in write.call_args_list[1].args[1]]
        self.assertEqual(middle[1::5], ['interface gpon-onu_1/1/1:1',
                                        'interface vport-1/1/1.1:1', 'pon-onu-mng gpon-onu_1/1/1:1'])
        from olt_driver import iface_to_c620
        self.assertEqual(preview.json['commands'].splitlines(), list(map(iface_to_c620, sent)))
        self.assertEqual(write.call_args.args[2], 90)
        self.assertTrue(all(call.kwargs['checked'] for call in write.call_args_list))
        insert.assert_called_once()



REGISTERED = 'onu 1 type F660 sn ZTEGC1234567\nonu 2 type F660 sn ZTEGC1234567'


def make_olt_run(test, state=None):
    """olt_run-заглушка: 'sh gpon onu state' -> test.state, чтение конфига порта -> сверка регистрации."""
    test.state = state or ['ONU Number: 0']
    test.state_reads = 0

    def fake(name, commands, timeout=30, **kw):
        first = commands[0][0] if isinstance(commands[0], tuple) else commands[0]
        if 'onu state' in first:
            test.state_reads += 1
            return test.state
        return [REGISTERED]
    return fake


class CopyWriteTests(unittest.TestCase):
    def setUp(self):
        self.client = _authenticated_client(copy_bp)
        self.config = {'host': 'olt.test', 'vendor': 'zte', 'prompt': '#',
                       'cmds': {'write': 'write all'}}
        self.enterContext(patch('routes.copy_onu.get_olt_config', return_value=self.config))
        self.read = self.enterContext(patch('routes.copy_onu.olt_run', side_effect=make_olt_run(self)))
        self.enterContext(patch('routes.copy_onu.db_conn', return_value=nullcontext(None)))
        self.insert = self.enterContext(patch('routes.copy_onu.execute'))
        self.audit = self.enterContext(patch('routes.copy_onu.audit'))
        self.socket = self.enterContext(patch('connection_manager.cm._sio'))
        self.payload = {'olt': 'OLT', 'target_port': 'gpon-olt_1/1/1',
                        'onus': [{'sn': 'ZTEGC1234567', 'type': 'F660'}]}

    def post(self, **changes):
        return self.client.post('/api/copy/write', json={**self.payload, **changes})

    def test_read_two_sections_in_one_session(self):
        from routes.copy_onu import _get_onu_full_config
        addr = 'gpon-onu_1/1/1:1'
        read = Mock(return_value=[f'interface {addr}\n description Test\n!',
                                  f'pon-onu-mng {addr}\n service 1 gemport 1 vlan 100\n!'])
        with patch('routes.copy_onu.olt_run', read):
            config = _get_onu_full_config('OLT', self.config, 'gpon-olt_1/1/1',
                                          '1', 'ZTEGC1234567', '', REGISTERED)
        read.assert_called_once_with('OLT', [(f'sh run interface {addr}', '#'),
                                             (f'sh onu running config {addr}', '#')],
                                     30, cfg=self.config)
        self.assertEqual(config['interface_lines'], ['description Test'])
        self.assertEqual(config['pon_mng_lines'], ['service 1 gemport 1 vlan 100'])

    def test_parallel_reads_use_idle_sessions_and_keep_port_order(self):
        from olt_rpc.copy_port import _read_port_sync
        from connection_manager import cm
        port = 'gpon-olt_1/1/1'
        raw = '\n'.join(f'onu {i} type F660 sn ZTEGC123456{i}' for i in range(1, 4))
        self.read.side_effect = None
        self.read.return_value = [raw]
        sessions = [Mock(connected=True) for _ in range(3)]
        for session in sessions:
            session.batch_lock.locked.return_value = False
        pool = Mock(sessions=sessions, waiting=0, _closed=False)
        second = threading.Event()

        def read_one(name, cfg, olt_port, oid, *args):
            if oid == '1':
                self.assertTrue(second.wait(2))
            if oid == '2':
                second.set()
            return {'onu_id': oid}

        with (patch.dict(cm._olt_pools, {'olt.test': pool}),
              patch('snmp_first.port_states', return_value=[]),
              patch('olt_driver.get_olt_config', return_value=self.config),
              patch('olt_driver.olt_run', return_value=[raw]),
              patch('routes.copy_onu._get_onu_full_config', side_effect=read_one),
              patch('connection_manager.cm._submit_bg', side_effect=lambda fn: asyncio.run(fn()))):
            self.assertEqual(cm.idle_olt_sessions('olt.test'), 3)
            rpc = _read_port_sync('OLT', port, 'all', 'user', 'deadbeef')
            second.clear()
            self.client.post('/api/copy/read', json={'olt': 'OLT', 'olt_port': port})
            local = self.socket.emit.call_args.args[1]
            for result in (rpc, local):
                self.assertEqual([o['onu_id'] for o in result['onus']], ['1', '2', '3'])
            sessions[1].connected = False
            sessions[2].batch_lock.locked.return_value = True
            self.assertEqual(cm.idle_olt_sessions('olt.test'), 1)

    def test_service_migration_batches_each_onu_and_waits_for_save(self):
        from olt_rpc.migration import migrate_onus
        from olt_rpc.operations import OperationLedger

        self.payload['onus'][0].update(interface_lines=['description Test'],
                                       pon_mng_lines=['service 1 gemport 1 vlan 100'])
        params = dict(self.payload, user='operator', operation_id='migration-00001')
        with (patch('olt_driver.get_olt_config', return_value=self.config),
              patch('olt_driver.olt_run', side_effect=make_olt_run(self)),
              patch('olt_driver.olt_run_write') as write,
              patch('db.db_conn', return_value=nullcontext(None)),
              patch('db.execute'), patch('logger.audit')):
            result = asyncio.run(migrate_onus(params, OperationLedger()))
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(write.call_count, 3)
        commands = write.call_args_list[1].args[1]
        self.assertIn(('description Test', '#'), commands)
        self.assertIn(('service 1 gemport 1 vlan 100', 'pon-onu-mng'), commands)
        self.assertEqual(write.call_args.args[1:], ([('write all', '#')], 90))
        self.assertTrue(all(call.kwargs['checked'] for call in write.call_args_list))

    def test_concurrent_alias_is_rejected_then_port_is_read_again(self):
        from routes.copy_onu import wait_for_local_copies

        jobs = []
        with (patch('connection_manager.cm._submit_bg', side_effect=jobs.append),
              patch('routes.copy_onu.olt_run_write')):
            first = self.post()
            self.assertEqual(first.json['assigned'][0]['new_port'], 'gpon-onu_1/1/1:1')
            self.assertEqual(self.post(olt='alias').status_code, 409)
            self.assertEqual(self.state_reads, 1)
            self.assertEqual(self.post(target_port='gpon-olt_1/1/2').status_code, 200)
            for job in jobs:
                self.assertFalse(wait_for_local_copies(0))
                asyncio.run(job())
            self.assertTrue(wait_for_local_copies(0))
            jobs.clear()
            self.state = ['gpon-onu_1/1/1:1 enable enable working 1(GPON)']
            second = self.post()
            self.assertEqual(second.json['assigned'][0]['new_port'], 'gpon-onu_1/1/1:2')
            asyncio.run(jobs.pop()())
        self.assertEqual(self.insert.call_count, 3)

    def test_unreadable_state_aborts_before_writing_and_releases_port(self):
        with patch('connection_manager.cm._submit_bg') as submit:
            for output in ('', '%Error 10', 'unexpected output'):
                self.state = [output]
                self.assertEqual(self.post().status_code, 502)
            submit.assert_not_called()
        self.insert.assert_not_called()

    def test_cli_rejection_stops_batch_and_prevents_success_history(self):
        from connection_manager import OltPool
        with patch('connection_manager._get_olt_pool_size', return_value=1):
            pool = OltPool('olt.test', 'user', '', 'Username:', 'Password:', '#', '')
        session = pool.sessions[0]
        session.disconnect = AsyncMock()
        self.payload['onus'][0].update(interface_lines=['description Test'],
                                       pon_mng_lines=['service 1 gemport 1 vlan 100'])
        for failed_command in ('conf t', 'description Test', 'write all'):
            with self.subTest(failed_command=failed_command):
                session.connected = True
                session.send = AsyncMock(side_effect=lambda cmd, *args, **kwargs:
                                         '%Code 100: rejected' if cmd == failed_command else '')

                def send_batch(olt, commands, timeout, *, checked, cfg):
                    self.assertTrue(checked)
                    return asyncio.run(pool.run_commands(commands, '#', timeout, checked=checked))

                with (patch('connection_manager.cm._submit_bg', side_effect=lambda fn: asyncio.run(fn())),
                      patch('routes.copy_onu.olt_run_write', side_effect=send_batch)):
                    self.assertEqual(self.post().status_code, 200)  # task accepted
                self.assertEqual(session.send.await_args.args[0], failed_command)
                self.insert.assert_not_called()
                self.assertIn('error:', self.audit.call_args.kwargs['result'])
                event = self.socket.emit.call_args.args[1]
                self.assertTrue(event['done'])
                self.assertIn('rejected', event['error'])

    def test_missing_prompt_does_not_retry_write(self):
        from connection_manager import OltSession
        session = OltSession('olt.test', 'user', '', 'Username:', 'Password:', '#', '')
        session.connected = True
        session.reader = Mock()
        session.reader.at_eof.return_value = False
        session.reader.read = AsyncMock(side_effect=asyncio.TimeoutError)
        writer = Mock()
        writer.drain = AsyncMock()
        session.writer = writer
        session._read_until = AsyncMock(side_effect=asyncio.TimeoutError)
        session.reconnect = AsyncMock()
        with patch.object(session, '_is_socket_alive', return_value=True):
            with self.assertRaises(TimeoutError):
                asyncio.run(session.send('write all', '#', 1, checked=True))
        written = [call.args[0] for call in writer.write.call_args_list]
        self.assertEqual([w for w in written if b'write all' in w], [b'write all\r\n'])
        self.assertIsNone(session.writer)
        session.reconnect.assert_not_awaited()


def _authenticated_client(blueprint):
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY='test')
    app.register_blueprint(blueprint)
    client = app.test_client()
    with client.session_transaction() as session:
        session['user'] = 'tester'
    return client


class TelegramImportTests(unittest.TestCase):
    def test_preserves_house_and_flat_numbers(self):
        address = 'ул. Ленина, 12, кв. 8'
        self.assertEqual(_clean_address(address), address)
        self.assertEqual(_clean_address(address + ', дата:12–14'), address)

    def test_import_reads_utf8_bom_and_releases_lock_after_error(self):
        client = _authenticated_client(address_bp)
        export = {'messages': [
            {'id': 1, 'text': 'ул. Ленина, 12'},
            {'id': 2, 'reply_to_message_id': 1, 'text': 'ZTEGC1234567'},
        ]}
        with (
            patch('db.load_settings', return_value={'tg_last_msg_id': 1}),
            patch('db.save_setting_key') as save_setting_key,
            patch('telegram_parser.save_address_book', return_value=1) as save_book,
            patch('routes.address.audit'),
        ):
            failed = client.post('/api/address/import', data={'file': (io.BytesIO(b'{'), 'export.json')})
            self.assertEqual(failed.status_code, 500)
            save_book.assert_not_called()
            save_setting_key.assert_not_called()

            encoded = json.dumps(export, ensure_ascii=False).encode('utf-8-sig')
            response = client.post('/api/address/import', data={'file': (io.BytesIO(encoded), 'export.json')})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['max_id'], 2)
            save_book.assert_called_once_with({'ZTEGC1234567': ('', 'ул. Ленина, 12')})
            save_setting_key.assert_called_once_with('tg_last_msg_id', 2)

    def test_second_import_gets_conflict(self):
        client = _authenticated_client(address_bp)
        with _telegram_import_lock:
            response = client.post('/api/address/import', data={'file': (io.BytesIO(b'{}'), 'export.json')})
        self.assertEqual(response.status_code, 409)

    def test_empty_import_does_not_open_database(self):
        with patch('db.db_conn') as db_conn:
            self.assertEqual(save_address_book({}), 0)
        db_conn.assert_not_called()

    def test_batch_inserts_and_updates_address_book(self):
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.execute('CREATE TABLE address_book (sn TEXT PRIMARY KEY, login TEXT, address TEXT, updated_at TEXT)')
            with patch('db.db_type', return_value='sqlite'), patch('db.db_conn', return_value=nullcontext(conn)):
                self.assertEqual(save_address_book({'SN1': ('', 'First'), 'SN2': ('2', 'Second')}), 2)
                self.assertEqual(save_address_book({'SN1': ('1', 'Updated')}), 1)
            rows = conn.execute('SELECT sn, login, address FROM address_book ORDER BY sn').fetchall()
        self.assertEqual(rows, [('SN1', '1', 'Updated'), ('SN2', '2', 'Second')])
