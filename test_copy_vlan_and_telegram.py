import asyncio
import io
import json
import runpy
import sqlite3
import sys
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
        config.__dict__.update(runpy.run_path(str(Path(__file__).with_name('config.py.example'))))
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
                  'prompt': '#', 'cmds': {'write': 'write',
                                          'run_olt_port': 'show running-config-interface {olt_port}'}}
        payload = {
            'olt': 'C620', 'target_port': 'gpon-olt_1/1/1', 'vlan_rules': self.rules,
            'onus': [{'sn': 'ZTEGC1234567', 'type': 'F660',
                      'vport_lines': ['service-port 100 user-vlan untagged vlan 100']}],
        }
        with (
            patch('routes.copy_onu.get_olt_config', return_value=config),
            patch('routes.copy_onu.olt_run', side_effect=[
                ['ONU Number: 0'], ['interface gpon_olt-1/1/1\n onu 1 type F660 sn ZTEGC1234567\n$']]),
            patch('routes.copy_onu.olt_run_write') as write,
            patch('connection_manager.cm._submit_bg', side_effect=asyncio.run),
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
        insert.assert_called_once()


class CopyWriteTests(unittest.TestCase):
    def setUp(self):
        self.client = _authenticated_client(copy_bp)
        self.config = {'host': 'olt.test', 'vendor': 'zte', 'prompt': '#',
                       'cmds': {'write': 'write all'}}
        self.enterContext(patch('routes.copy_onu.get_olt_config', return_value=self.config))
        self.read = self.enterContext(patch('routes.copy_onu.olt_run', return_value=['ONU Number: 0']))
        self.enterContext(patch('routes.copy_onu.db_conn', return_value=nullcontext(None)))
        self.insert = self.enterContext(patch('routes.copy_onu.execute'))
        self.audit = self.enterContext(patch('routes.copy_onu.audit'))
        self.socket = self.enterContext(patch('connection_manager.cm._sio'))
        self.payload = {'olt': 'OLT', 'target_port': 'gpon-olt_1/1/1',
                        'onus': [{'sn': 'ZTEGC1234567', 'type': 'F660'}]}

    def post(self, **changes):
        return self.client.post('/api/copy/write', json={**self.payload, **changes})

    def test_concurrent_alias_is_rejected_then_port_is_read_again(self):
        jobs = []
        with (patch('connection_manager.cm._submit_bg', side_effect=jobs.append),
              patch('routes.copy_onu.olt_run_write')):
            first = self.post()
            self.assertEqual(first.json['assigned'][0]['new_port'], 'gpon-onu_1/1/1:1')
            self.assertEqual(self.post(olt='alias').status_code, 409)
            self.read.assert_called_once()
            self.assertEqual(self.post(target_port='gpon-olt_1/1/2').status_code, 200)
            self.read.return_value = ['onu 1 type F660 sn ZTEGC1234567']
            for job in jobs:
                asyncio.run(job)
            jobs.clear()
            self.read.return_value = ['gpon-onu_1/1/1:1 enable enable working 1(GPON)']
            second = self.post()
            self.assertEqual(second.json['assigned'][0]['new_port'], 'gpon-onu_1/1/1:2')
            self.read.return_value = ['onu 2 type F660 sn ZTEGC1234567']
            asyncio.run(jobs.pop())
        self.assertEqual(self.insert.call_count, 3)

    def test_unreadable_state_aborts_before_writing_and_releases_port(self):
        with patch('connection_manager.cm._submit_bg') as submit:
            for output in ('', '%Error 10', 'unexpected output'):
                self.read.return_value = [output]
                self.assertEqual(self.post().status_code, 502)
            submit.assert_not_called()
        self.insert.assert_not_called()

    def test_cli_rejection_stops_batch_and_prevents_success_history(self):
        from connection_manager import OltPool
        with patch('connection_manager._get_olt_pool_size', return_value=1):
            pool = OltPool('olt.test', 'user', '', 'Username:', 'Password:', '#', '')
        session = pool.sessions[0]
        session.disconnect = AsyncMock()
        for failed_command in ('conf t', 'write all'):
            with self.subTest(failed_command=failed_command):
                session.connected = True
                self.read.side_effect = [['ONU Number: 0'], ['onu 1 type F660 sn ZTEGC1234567']]
                session.send = AsyncMock(side_effect=lambda cmd, *args, **kwargs:
                                         '%Code 100: rejected' if cmd == failed_command else '')

                def send_batch(olt, commands, timeout, *, checked, cfg):
                    self.assertTrue(checked)
                    return asyncio.run(pool.run_commands(commands, '#', timeout, checked=checked))

                with (patch('connection_manager.cm._submit_bg', side_effect=asyncio.run),
                      patch('routes.copy_onu.olt_run_write', side_effect=send_batch)):
                    self.assertEqual(self.post().status_code, 200)  # task accepted
                self.assertEqual(session.send.await_args.args[0], failed_command)
                self.insert.assert_not_called()
                self.assertIn('error:', self.audit.call_args.kwargs['result'])
                event = self.socket.emit.call_args.args[1]
                self.assertTrue(event['done'])
                self.assertIn('rejected', event['error'])

    def test_wrong_registered_serial_blocks_configuration_and_history(self):
        self.read.side_effect = [['ONU Number: 0'], [
            'interface gpon-olt_1/1/1\n onu 1 type F660 sn OTHER\n!\n'
            'interface gpon-olt_1/1/2\n onu 1 type F660 sn ZTEGC1234567\n!']]
        with (patch('connection_manager.cm._submit_bg', side_effect=asyncio.run),
              patch('routes.copy_onu.olt_run_write') as write):
            self.assertEqual(self.post().status_code, 200)
        write.assert_called_once()  # only registration, before subscriber configuration
        self.insert.assert_not_called()
        self.assertIn('ZTEGC1234567', self.socket.emit.call_args.args[1]['error'])

    def test_reads_cannot_interleave_with_checked_batch_on_same_session(self):
        from connection_manager import OltPool

        async def run():
            with patch('connection_manager._get_olt_pool_size', return_value=2):
                pool = OltPool('olt.test', 'user', '', 'Username:', 'Password:', '#', '')
            writing = asyncio.Event()
            release = asyncio.Event()

            async def first_send(cmd, *args, **kwargs):
                if cmd == 'phase one':
                    writing.set()
                    await release.wait()
                return ''

            first, second = pool.sessions
            first.connected = second.connected = True
            first.send = AsyncMock(side_effect=first_send)
            second.send = AsyncMock(return_value='state')
            task = asyncio.create_task(pool.run_commands(['phase one', 'phase two'], '#', checked=True))
            try:
                await asyncio.wait_for(writing.wait(), 2)
                self.assertEqual(await pool.run_commands(['read'], '#'), ['state'])
            finally:
                release.set()
                await task
            self.assertEqual([call.args[0] for call in first.send.await_args_list],
                             ['phase one', 'phase two'])
        asyncio.run(run())

    def test_missing_prompt_does_not_retry_write(self):
        from connection_manager import OltSession
        session = OltSession('olt.test', 'user', '', 'Username:', 'Password:', '#', '')
        session.connected = True
        session.reader = Mock()
        session.reader.at_eof.return_value = False
        session.reader.read = AsyncMock(side_effect=asyncio.TimeoutError)
        session.writer = Mock()
        session.writer.drain = AsyncMock()
        session._read_until = AsyncMock(side_effect=asyncio.TimeoutError)
        session.reconnect = AsyncMock()
        with patch.object(session, '_is_socket_alive', return_value=True):
            with self.assertRaises(TimeoutError):
                asyncio.run(session.send('write all', '#', 1, checked=True))
        session.writer.write.assert_called_once()
        session.reconnect.assert_not_awaited()


def _authenticated_client(blueprint):
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY='test')
    app.register_blueprint(blueprint)
    client = app.test_client()
    with client.session_transaction() as session:
        session['user'] = 'tester'
    return client


class SettingsResponseTests(unittest.TestCase):
    def test_esb_token_visibility_depends_on_role(self):
        from routes.settings import settings_bp
        client = _authenticated_client(settings_bp)
        settings = {'esb': {'token': 'test-only', 'url': 'https://esb.test'}}
        for role, expected in [('user', '***'), ('admin', 'test-only')]:
            with (self.subTest(role=role), patch('routes.settings.load_settings', return_value=settings),
                  patch('db.load_users', return_value={'tester': {'role': role}})):
                response = client.get('/api/settings')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json['esb'], {'token': expected, 'url': 'https://esb.test'})
                if role == 'user':
                    self.assertNotIn(b'test-only', response.data)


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
            patch('db.save_settings') as save_settings,
            patch('telegram_parser.save_address_book', return_value=1) as save_book,
            patch('routes.address.audit'),
        ):
            failed = client.post('/api/address/import', data={'file': (io.BytesIO(b'{'), 'export.json')})
            self.assertEqual(failed.status_code, 500)
            save_book.assert_not_called()
            save_settings.assert_not_called()

            encoded = json.dumps(export, ensure_ascii=False).encode('utf-8-sig')
            response = client.post('/api/address/import', data={'file': (io.BytesIO(encoded), 'export.json')})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['max_id'], 2)
            save_book.assert_called_once_with({'ZTEGC1234567': ('', 'ул. Ленина, 12')})
            save_settings.assert_called_once_with({'tg_last_msg_id': 2})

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
