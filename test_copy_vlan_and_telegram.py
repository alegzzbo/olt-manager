import io
import json
import runpy
import sqlite3
import sys
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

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
