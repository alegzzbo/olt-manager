import tests  # noqa: F401  (герметичная среда: tests/__init__.py)

import datetime
import http.server
import os
import threading
import unittest
import urllib.error
import warnings
from unittest.mock import patch

from cryptography.fernet import Fernet
from flask import Flask
from werkzeug.security import generate_password_hash

import auth
import crypto
import db
import urlguard
from cli_safe import UnsafeCommand, assert_safe_cmd, check_cli_line, check_cli_lines
from timeutil import utcnow
from validators import (ValidationError, const_eq, parse_copy_write,
                        parse_reg_register)


def _make_app(**env):
    """Настоящий create_app() без фоновых потоков и БД."""
    import app as appmod
    with patch.dict(os.environ, env), \
         patch('app._do_background_init'), patch('app.threading.Thread'):
        return appmod.create_app()


class CliSafeTests(unittest.TestCase):
    def test_assert_safe_cmd_rejects_control_chars(self):
        for bad in ('a\nreload', 'a\rb', 'a\x00', 'a\x1ab', 'a\tb', 'a\xffb', ('x\ny', '#')):
            with self.assertRaises(UnsafeCommand, msg=repr(bad)):
                assert_safe_cmd(bad)
        assert_safe_cmd('show running-config')
        assert_safe_cmd(('interface gpon-onu_1/1/1:1', '#'))

    def test_denylist_blocks_device_management(self):
        for bad in ('reload', 'no username admin', 'username x password y', 'exit', '!',
                    'configure terminal', 'copy running-config tftp://x', 'snmp-server community x',
                    'interface gpon-olt_1/1/1', 'write erase', 'end', 'enable password x'):
            with self.assertRaises(UnsafeCommand, msg=bad):
                check_cli_line(bad)

    def test_default_ui_lines_are_allowed(self):
        for ok in ('description Иванов', 'service-port 1 vport 1 user-vlan 100 vlan 100',
                   'port-identification format PPPOE vport 1', 'pppoe-intermediate-agent enable vport 1',
                   'service INET gemport 1 vlan 100', 'vlan port eth_0/1 mode hybrid def-vlan 100',
                   'vlan-filter ethuni eth_0/1 pri 0 vlan 100', 'interface eth eth_0/1 speed auto',
                   'onu-vlan ethuni eth_0/1 up-mode add up-pri 0 up-vlan 100 down-mode untag',
                   'security-mgmt 1 state enable mode forward protocol web'):
            self.assertEqual(check_cli_line(ok), ok)

    def test_block_limits(self):
        self.assertEqual(check_cli_lines('a b\n\n  c d  \r\n'), 'a b\nc d')
        with self.assertRaises(UnsafeCommand):
            check_cli_lines('\n'.join(['x'] * 201))
        with self.assertRaises(UnsafeCommand):
            check_cli_line('x' * 257)


class ValidatorInjectionTests(unittest.TestCase):
    BASE = {'olt': 'OLT1', 'olt_port': 'gpon-olt_1/1/1', 'sn': 'ZTEGC0000001', 'vlan': '100', 'lead': 1}

    def reg(self, **extra):
        return parse_reg_register({**self.BASE, **extra})

    def test_good_payload(self):
        out = self.reg(gem_services=[{'name': 'INET', 'vlan': 100}], eth_vlans={'eth1': '200'},
                       interface_cmds='description x\nservice-port 1 vport 1 user-vlan 100 vlan 100',
                       pon_mng_cmds='service INET gemport 1 vlan 100')
        self.assertEqual(out['gem_services'], [{'name': 'INET', 'vlan': '100'}])
        self.assertEqual(out['eth_vlans'], {'eth1': '200'})
        self.assertIn('description x', out['interface_cmds'])

    def test_gem_services_injection(self):
        for gem in ([{'name': 'INET\nreload', 'vlan': 100}], [{'name': 'INET', 'vlan': '100\nreload'}],
                    [{'name': 'a b', 'vlan': 100}], [{'name': 'INET', 'vlan': 5000}], 'x', [1]):
            with self.assertRaises(ValidationError, msg=repr(gem)):
                self.reg(gem_services=gem)

    def test_eth_vlans_injection(self):
        for eth in ({'eth1': '10\nreload'}, {'eth1; reload': '10'}, {'eth1': 9999}, [1]):
            with self.assertRaises(ValidationError, msg=repr(eth)):
                self.reg(eth_vlans=eth)

    def test_free_form_blocks(self):
        for field, bad in (('interface_cmds', 'description x\nreload'),
                           ('pon_mng_cmds', 'username admin password x'),
                           ('interface_extra', 'exit'), ('pon_mng_extra', 'x\x1ay')):
            with self.assertRaises(ValidationError, msg=field):
                self.reg(**{field: bad})

    def test_copy_write_onus(self):
        base = {'olt': 'OLT1', 'target_port': 'gpon-olt_1/1/1', 'operator': 'o', 'notes': ''}
        good = {'sn': 'ZTEGC0000001', 'type': 'ZTEG-F660', 'profile': 'line simple',
                'interface_lines': ['description a'], 'pon_mng_lines': ['service INET gemport 1 vlan 10']}
        self.assertEqual(parse_copy_write({**base, 'onus': [good]})['onus'][0]['sn'], 'ZTEGC0000001')
        for patch_ in ({'sn': 'bad sn'}, {'type': 'T\nreload'}, {'profile': 'p\nreload'},
                       {'interface_lines': ['description a', 'reload']},
                       {'pon_mng_lines': ['a\nb']}, {'vport_lines': 'x'}):
            with self.assertRaises(ValidationError, msg=repr(patch_)):
                parse_copy_write({**base, 'onus': [{**good, **patch_}]})

    def test_connection_manager_rejects_before_connecting(self):
        from connection_manager import cm
        with self.assertRaises(UnsafeCommand):
            cm.olt_run('192.0.2.1', 'u', 'p', ['show version', 'x\nreload'])

    def test_const_eq(self):
        self.assertTrue(const_eq('abc', 'abc'))
        self.assertFalse(const_eq('abc', 'abd'))
        self.assertFalse(const_eq('ключ', 'key'))      # не-ASCII не роняет сравнение
        self.assertTrue(const_eq('ключ', 'ключ'))


class AppSecurityTests(unittest.TestCase):
    USERS = {'bob': {'password': generate_password_hash('secret123'), 'role': 'user', 'prefs': {}}}
    XHR = {'X-Requested-With': 'XMLHttpRequest'}

    @classmethod
    def setUpClass(cls):
        cls.app = _make_app()

    def setUp(self):
        auth._login_attempts.clear()
        self.client = self.app.test_client()

    def login(self, client=None, headers=None, **body):
        return (client or self.client).post(
            '/api/auth/login', json=body or {'username': 'bob', 'password': 'secret123'},
            headers={**self.XHR, **(headers or {})})

    def test_body_limit_before_auth(self):
        r = self.client.post('/api/auth/login', data=b'x' * (3 * 1024 * 1024),
                             content_type='application/json')
        self.assertEqual(r.status_code, 413)

    def test_deeply_nested_json_is_400_not_500(self):
        r = self.client.post('/api/auth/login', data='[' * 5000 + ']' * 5000,
                             content_type='application/json', headers=self.XHR)
        self.assertEqual(r.status_code, 400)

    def test_login_input_hardening(self):
        with patch('auth.load_users', return_value=self.USERS):
            self.assertEqual(self.login(username=123, password='x').status_code, 400)
            self.assertEqual(self.login(username='bob', password=['x']).status_code, 400)
            self.assertEqual(self.login(username='bob', password='x' * 5000).status_code, 401)
            self.assertEqual(self.login(username='ghost', password='x').status_code, 401)
            self.assertEqual(self.login().status_code, 200)

    def test_interface_like_password_reaches_login_unchanged(self):
        password = 'test gpon_onu-1/1/1:1'
        users = {'bob': dict(self.USERS['bob'], password=generate_password_hash(password))}
        with patch('auth.load_users', return_value=users):
            self.assertEqual(self.login(username='bob', password=password).status_code, 200)

    def test_only_interface_fields_are_normalized(self):
        from flask import request
        onu, port = 'gpon_onu-1/1/1:1', 'gpon_olt-1/1/1'
        body = {'target_port': port, 'matches': [{'onu_iface': onu, 'description': onu}],
                'token': port, 'ports': [port], 'password': onu}
        with self.app.test_request_context('/local', method='POST', json=body,
                                           query_string={'port': [port, port], 'login': onu}):
            request.view_args = {'onu_addr': onu, 'olt_name': port}
            normalize = next(f for f in self.app.before_request_funcs[None] if f.__name__ == '_canon_iface_names')
            normalize()
            self.assertEqual(request.get_json(), {
                'target_port': 'gpon-olt_1/1/1', 'ports': ['gpon-olt_1/1/1'],
                'matches': [{'onu_iface': 'gpon-onu_1/1/1:1', 'description': onu}],
                'token': port, 'password': onu})
            self.assertEqual(request.args.getlist('port'), ['gpon-olt_1/1/1'] * 2)
            self.assertEqual(request.args['login'], onu)
            self.assertEqual(request.view_args, {'onu_addr': 'gpon-onu_1/1/1:1', 'olt_name': port})

    def test_spoofed_xff_does_not_bypass_login_limit(self):
        with patch('auth.load_users', return_value=self.USERS):
            codes = [self.login(username='bob', password='wrong',
                                headers={'X-Forwarded-For': f'10.0.0.{i}'}).status_code
                     for i in range(14)]
        self.assertIn(429, codes)

    def test_trusted_proxy_uses_forwarded_address(self):
        app = _make_app(OLT_TRUSTED_PROXIES='1')
        client = app.test_client()
        with patch('auth.load_users', return_value=self.USERS):
            codes = [self.login(client=client, username='bob', password='wrong',
                                headers={'X-Forwarded-For': f'10.0.0.{i}'}).status_code
                     for i in range(14)]
        self.assertNotIn(429, codes)       # у каждого клиента за прокси свой счётчик

    def test_deleted_user_loses_session_immediately(self):
        with patch('auth.load_users', return_value=self.USERS):
            self.assertEqual(self.login().status_code, 200)
            self.assertEqual(self.client.get('/api/auth/me').status_code, 200)
        with patch('auth.load_users', return_value={'other': self.USERS['bob']}):
            self.assertEqual(self.client.get('/api/auth/me').status_code, 401)
        with patch('auth.load_users', return_value=self.USERS):      # сессия очищена: нужен новый вход
            self.assertEqual(self.client.get('/api/auth/me').status_code, 401)

    def test_password_change_revokes_session(self):
        with patch('auth.load_users', return_value=self.USERS):
            self.assertEqual(self.login().status_code, 200)
        changed = {'bob': {**self.USERS['bob'], 'password': generate_password_hash('new-secret123')}}
        with patch('auth.load_users', return_value=changed):
            self.assertEqual(self.client.get('/api/auth/me').status_code, 401)
        with patch('auth.load_users', return_value=self.USERS):
            self.assertEqual(self.client.get('/api/auth/me').status_code, 401)

    def test_db_outage_does_not_wipe_session(self):
        with patch('auth.load_users', return_value=self.USERS):
            self.login()
        with patch('auth.load_users', return_value={}):               # сбой БД: отказ, но без стирания
            self.assertEqual(self.client.get('/api/auth/me').status_code, 401)
        with patch('auth.load_users', return_value=self.USERS):
            self.assertEqual(self.client.get('/api/auth/me').status_code, 200)

    def test_role_change_applies_without_relogin(self):
        with patch('auth.load_users', return_value=self.USERS):
            self.login()
        promoted = {'bob': {**self.USERS['bob'], 'role': 'installer'}}
        with patch('auth.load_users', return_value=promoted):
            self.client.get('/api/auth/me')
            with self.client.session_transaction() as s:
                self.assertEqual(s['role'], 'installer')

    def test_installer_guard_sees_current_role(self):
        installer = {'bob': {**self.USERS['bob'], 'role': 'installer'}}
        with patch('auth.load_users', return_value=self.USERS):
            self.login()
        with patch('auth.load_users', return_value=installer):
            self.assertEqual(self.client.get('/api/settings').status_code, 403)

    def test_last_admin_cannot_be_demoted_or_deleted(self):
        users = {'admin': {**self.USERS['bob'], 'role': 'admin'},
                 'root2': {**self.USERS['bob'], 'role': 'admin'}}
        with patch('auth.load_users', return_value=users), \
             patch('auth.update_user') as update:
            self.login(username='admin', password='secret123')
            post = lambda **b: self.client.post('/api/auth/users', json=b, headers=self.XHR)
            self.assertEqual(post(action='delete', username='admin').status_code, 400)   # admin
            self.assertEqual(post(action='delete', username='root2').status_code, 200)   # есть второй
            update.assert_called_once_with('delete', 'root2', role='user', password='')
            users.pop('root2')
            self.assertEqual(post(action='change_role', username='admin', role='user').status_code, 400)


class UserTransactionTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('db.DB_PATH', os.path.join(directory, 'users.db')))
        self.enterContext(patch('db.get_db', side_effect=db._connect_sqlite))
        db._invalidate_users_cache()
        self.addCleanup(db._invalidate_users_cache)
        with db.db_conn() as conn:
            conn.executescript(db._SCHEMA_SQLITE)

    def test_parallel_adds_and_targeted_updates_preserve_other_fields(self):
        from concurrent.futures import ThreadPoolExecutor
        barrier = threading.Barrier(2)

        def add(name):
            barrier.wait(timeout=5)
            db.update_user('add', name, role='user', password='hash')

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(add, ['a', 'b']))
        self.assertEqual(set(db.load_users()), {'a', 'b'})
        with self.assertRaises(ValueError):
            db.update_user('add', 'a', role='admin', password='other')
        db.set_user_pref('a', 'theme', 'light')
        db.update_user('change_role', 'a', role='installer', password='')
        db.update_user('change_password', 'b', role='user', password='new')
        a = db.load_users(username='a')
        self.assertEqual(set(a), {'a'})
        self.assertEqual(a['a']['prefs']['theme'], 'light')
        self.assertEqual(a['a']['role'], 'installer')
        self.assertEqual(db.load_users(username='b')['b']['password'], 'new')
        db.update_user('delete', 'a', role='user', password='')
        self.assertIsNone(db.load_users(username='a')['a'])

    def test_last_admin_is_checked_inside_transaction(self):
        db.update_user('add', 'root', role='admin', password='hash')
        for action in ('change_role', 'delete'):
            with self.assertRaises(ValueError):
                db.update_user(action, 'root', role='user', password='')
        self.assertEqual(db.load_users()['root']['role'], 'admin')


class SessionTimeoutTests(unittest.TestCase):
    XHR = AppSecurityTests.XHR

    @classmethod
    def setUpClass(cls):
        cls.app = _make_app()

    def setUp(self):
        self.client = self.app.test_client()
        self.settings = {'session_timeout_mode': 'idle', 'session_timeout_min': 1}
        self.user = {'password': 'test', 'role': 'user'}
        self.enterContext(patch('auth.load_users', return_value={'bob': self.user}))
        self.enterContext(patch('auth.check_password_hash', return_value=True))
        self.enterContext(patch('db.load_settings', return_value=self.settings))
        self.clock = self.enterContext(patch('auth.time'))
        self.start = datetime.datetime.now().timestamp()
        self.clock.time.return_value = self.start

    def login(self, client=None):
        response = (client or self.client).post('/api/auth/login', json={'username': 'bob', 'password': 'test'})
        self.assertEqual(response.status_code, 200)

    def test_pre_upgrade_cookie_requires_new_login(self):
        self.login()
        with self.client.session_transaction() as old:
            for key in ('login_id', 'login_at', 'active_at', 'timeout_policy'):
                del old[key]
        self.assertEqual(self.client.get('/api/auth/me').status_code, 401)
        self.login()
        self.assertEqual(self.client.get('/api/auth/me').status_code, 200)

    def test_idle_only_explicit_input_renews_a_live_session(self):
        self.login()
        self.clock.time.return_value = self.start + 45
        self.assertNotIn('Set-Cookie', self.client.get('/api/version').headers)
        self.assertEqual(self.client.get('/api/auth/me').json['expires_in'], 15)
        self.assertEqual(self.client.post('/api/auth/activity', json={}).status_code, 403)
        response = self.client.post('/api/auth/activity', headers=self.XHR)
        self.assertEqual(response.json['expires_in'], 60)
        self.assertIn('Set-Cookie', response.headers)
        self.clock.time.return_value = self.start + 104
        self.assertEqual(self.client.get('/api/auth/me').json['expires_in'], 1)
        self.clock.time.return_value += 1
        self.assertEqual(self.client.post('/api/auth/activity', headers=self.XHR).status_code, 401)
        self.assertEqual(self.client.get('/api/auth/me').status_code, 401)

    def test_absolute_installer_does_not_extend_login(self):
        self.settings['session_timeout_mode'] = 'absolute'
        self.user['role'] = 'installer'
        self.login()
        self.assertIn(b'js/session.js', self.client.get('/installer').data)
        self.clock.time.return_value += 50
        response = self.client.post('/api/auth/activity', headers=self.XHR)
        self.assertEqual(response.json['expires_in'], 10)
        self.assertNotIn('Set-Cookie', response.headers)
        self.clock.time.return_value += 10
        self.assertEqual(self.client.get('/installer').status_code, 302)
        self.assertEqual(self.client.get('/api/v1/olt/unconfigured').status_code, 401)

    def test_policy_change_affects_existing_login(self):
        self.settings.clear()
        self.login()
        self.assertEqual(self.client.get('/api/auth/me').json['expires_in'], 86400)
        self.clock.time.return_value += 90
        self.client.post('/api/auth/activity', headers=self.XHR)
        self.settings.update(session_timeout_mode='absolute', session_timeout_min=1)
        self.assertEqual(self.client.get('/api/auth/me').status_code, 401)

    def test_expired_socket_is_disconnected_per_login(self):
        import app as appmod
        import socket_access
        other = self.app.test_client()
        self.login()
        self.login(other)
        self.enterContext(patch('socket_access._watcher', None))
        with patch('socket_access.Thread'), patch('socket_access.time', self.clock):
            sockets = [appmod.socketio.test_client(self.app, flask_test_client=c) for c in (self.client, other)]
            for sock in sockets:
                self.addCleanup(lambda s=sock: s.is_connected() and s.disconnect())
            self.assertTrue(all(s.is_connected() for s in sockets))
            self.clock.time.return_value += 40
            with patch('cluster_state.publish_control') as publish:
                self.client.post('/api/auth/activity', headers=self.XHR)
                self.assertEqual(publish.call_args.args[0], 'session_activity')
            self.clock.time.return_value += 20
            socket_access._expire_sessions(appmod.socketio)
            self.assertTrue(sockets[0].is_connected())
            self.assertFalse(sockets[1].is_connected())
            self.assertFalse(appmod.socketio.test_client(self.app, flask_test_client=other).is_connected())

    def test_admin_stop_window_validation(self):
        self.login()
        self.user['role'] = 'admin'
        def post(data):
            return self.client.post('/api/settings', headers=self.XHR, json={'incidents': data})
        with patch('routes.settings.load_settings', return_value=self.settings), \
             patch('routes.settings.save_settings') as save, patch('routes.settings.invalidate_settings_cache'), \
             patch('routes.settings._apply_local_olt_runtime_settings'), patch('routes.settings.cm.stop_oxidized_timer'):
            for key in ('stop_before_min', 'stop_after_min'):
                for bad in (-1, 1441, 1.5, True, '60', None):
                    self.assertEqual(post({key: bad}).status_code, 400)
            save.assert_not_called()
            offsets = {'stop_before_min': 0, 'stop_after_min': 1440}
            self.assertEqual(post(offsets).status_code, 200)
            self.assertEqual(save.call_args.args[0]['incidents'], offsets)

    def test_admin_gets_actionable_error_without_encryption_key(self):
        self.login()
        self.user['role'] = 'admin'
        with patch('routes.settings.load_settings', return_value=self.settings), \
             patch.dict(os.environ, {'OLT_ENCRYPT_KEY': ''}), patch('db.execute') as execute:
            response = self.client.post('/api/settings', headers=self.XHR,
                                        json={'olt_credentials': {'password': 'private-value'}})
            self.assertEqual(response.status_code, 503)
            self.assertIn('OLT_ENCRYPT_KEY', response.json['error'])
            self.assertNotIn('private-value', response.json['error'])
            execute.assert_not_called()

    def test_admin_can_save_only_valid_timeout(self):
        self.login()
        self.assertEqual(self.client.post('/api/settings', json=self.settings, headers=self.XHR).status_code, 403)
        self.user['role'] = 'admin'
        with patch('routes.settings.load_settings', return_value=self.settings), \
             patch('routes.settings.save_settings') as save, patch('routes.settings.invalidate_settings_cache'), \
             patch('routes.settings._apply_local_olt_runtime_settings'), patch('routes.settings.cm.stop_oxidized_timer'):
            for value in (0, -1, 43201, 1.5, True, '60', None):
                result = self.client.post('/api/settings', headers=self.XHR, json={'session_timeout_min': value})
                self.assertEqual(result.status_code, 400)
            self.assertEqual(self.client.post('/api/settings', headers=self.XHR,
                                              json={'session_timeout_mode': 'unknown'}).status_code, 400)
            save.assert_not_called()
            result = self.client.post('/api/settings', headers=self.XHR, json={'session_timeout_mode': 'absolute'})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(save.call_args.args[0]['session_timeout_min'], 1)
            self.assertEqual(save.call_args.args[0]['session_timeout_mode'], 'absolute')


class ApiKeyTests(unittest.TestCase):
    def setUp(self):
        from routes.api_v1 import api_v1
        app = Flask(__name__)
        app.secret_key = 't'
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        with self.client.session_transaction() as s:
            s['user'] = 'adm'
        self.keys = []
        self.saved = []
        self.enterContext(patch('db.load_users', return_value={'adm': {'role': 'admin', 'password': ''}}))
        self.enterContext(patch('routes.api_v1.load_settings', side_effect=lambda: {'api_keys': list(self.keys)}))
        self.enterContext(patch('routes.api_v1.save_settings', side_effect=self.saved.append))

    def revoke(self, prefix, **body):
        return self.client.delete(f'/api/v1/keys/{prefix}', json=body)

    def test_short_prefix_and_ambiguous_match_do_nothing(self):
        self.keys[:] = [{'name': 'x', 'key': 'aaaaaaaa11'}, {'name': 'y', 'key': 'aaaaaaaa22'}]
        self.assertEqual(self.revoke('a', action='delete').status_code, 404)
        self.assertEqual(self.revoke('aaaaaaaa', action='delete').status_code, 409)
        self.assertEqual(self.saved, [])

    def test_unique_prefix_deletes_exactly_one(self):
        self.keys[:] = [{'name': 'x', 'key': 'aaaaaaaa11'}, {'name': 'y', 'key': 'aaaaaaaa22'}]
        self.assertEqual(self.revoke('aaaaaaaa11', action='delete').status_code, 200)
        self.assertEqual([k['name'] for k in self.saved[-1]['api_keys']], ['y'])

    def test_duplicate_names_and_bad_action(self):
        self.keys[:] = [{'name': 'n', 'key': 'k1k1k1k1k1'}, {'name': 'n', 'key': 'k2k2k2k2k2'}]
        self.assertEqual(self.revoke('n').status_code, 409)
        self.keys[:] = [{'name': 'n', 'key': 'k1k1k1k1k1'}]
        self.assertEqual(self.revoke('n', action='explode').status_code, 400)
        self.assertEqual(self.saved, [])

    def test_disable_enable(self):
        self.keys[:] = [{'name': 'n', 'key': 'k1k1k1k1k1', 'enabled': True}]
        self.revoke('n')
        self.assertFalse(self.saved[-1]['api_keys'][0]['enabled'])
        self.revoke('n', action='enable')
        self.assertTrue(self.saved[-1]['api_keys'][0]['enabled'])

    def test_create_rejects_duplicate_name(self):
        self.keys[:] = [{'name': 'n', 'key': 'k1k1k1k1k1'}]
        r = self.client.post('/api/v1/keys', json={'name': 'n'})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.client.post('/api/v1/keys', json={'name': 5}).status_code, 400)

    def test_non_ascii_api_key_header_is_not_500(self):
        self.keys[:] = [{'name': 'n', 'key': 'abc', 'role': 'user'}]
        r = self.client.get('/api/v1/health', headers={'X-API-Key': 'ключ'.encode('utf-8')})
        self.assertLess(r.status_code, 500)


class UrlGuardTests(unittest.TestCase):
    def test_blocked_targets(self):
        for url in ('http://127.0.0.1/', 'http://localhost/', 'http://2130706433/', 'http://127.1/',
                    'http://0.0.0.0/', 'http://[::1]/', 'http://[::ffff:127.0.0.1]/',
                    'http://169.254.169.254/latest/meta-data', 'file:///etc/passwd', 'ftp://x/', 'http:///x'):
            with self.assertRaises(ValueError, msg=url):
                urlguard.validate_url(url)

    def test_private_networks_allowed(self):
        for url in ('http://10.0.0.5:8888/nodes.json', 'https://192.168.1.10/', 'http://172.16.0.1/'):
            urlguard.validate_url(url)

    def test_oxidized_helper_uses_guard(self):
        from routes.oxidized import _oxidized_get
        with self.assertRaises(ValueError):
            _oxidized_get('http://127.0.0.1:8888', '/nodes.json')

    def test_redirects_are_not_followed(self):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header('Location', 'http://169.254.169.254/')
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urlguard._OPENER.open(f'http://127.0.0.1:{srv.server_port}/', timeout=3)
            self.assertEqual(cm.exception.code, 302)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_esb_default_url_not_hardcoded(self):
        from routes import esb
        self.assertNotIn('webhook', esb._ESB_DEFAULT)


class CryptoStrictTests(unittest.TestCase):
    SETTINGS = {'olts': [{'name': 'o', 'password': 'pw'}], 'api_keys': [{'name': 'k', 'key': 'secretkey'}],
                'esb': {'token': 'esbtok', 'url': 'https://esb.example.com/webhook/abc'}, '_secret_key': 'sess'}

    def test_no_database_key_created_without_environment_key(self):
        with patch.dict(os.environ, {'OLT_ENCRYPT_KEY': ''}), \
             patch('crypto._fernet_cache', None), patch('crypto._fernet_source', None), \
             patch('db.db_conn'), patch('db.fetchone', return_value=None), patch('db.execute') as execute:
            self.assertIsNone(crypto._get_fernet())
            with self.assertRaises(crypto.CryptoUnavailable):
                crypto.encrypt_settings(self.SETTINGS, strict=True)
            execute.assert_not_called()

    def test_legacy_key_is_read_only_until_moved_to_environment(self):
        key = Fernet.generate_key()
        stored = 'enc:' + Fernet(key).encrypt(b'old').decode()
        with patch.dict(os.environ, {'OLT_ENCRYPT_KEY': ''}), \
             patch('crypto._fernet_cache', None), patch('crypto._fernet_source', None), \
             patch('db.db_conn'), patch('db.fetchone', return_value={'value': key.decode()}):
            self.assertEqual(crypto.decrypt_value(stored), 'old')
            with self.assertRaises(crypto.CryptoUnavailable):
                crypto.encrypt_settings(self.SETTINGS, strict=True)
            os.environ['OLT_ENCRYPT_KEY'] = key.decode()
            encrypted = crypto.encrypt_settings(self.SETTINGS, strict=True)
            self.assertEqual(crypto.decrypt_settings(encrypted), self.SETTINGS)
            self.assertEqual(crypto.decrypt_value(stored), 'old')

    def test_fail_closed_without_cipher(self):
        with patch('crypto._get_fernet', return_value=None):
            with self.assertRaises(crypto.CryptoUnavailable):
                crypto.encrypt_settings(self.SETTINGS, strict=True)
            self.assertEqual(crypto.encrypt_settings(self.SETTINGS)['olts'][0]['password'], 'pw')
            with patch.dict(os.environ, {'OLT_ALLOW_PLAINTEXT_SECRETS': '1'}):
                crypto.encrypt_settings(self.SETTINGS, strict=True)

    def test_save_settings_does_not_write_plaintext(self):
        with patch('crypto._get_fernet', return_value=None), \
             patch('db.db_conn', side_effect=AssertionError('БД не должна вызываться')):
            with self.assertRaises(crypto.CryptoUnavailable):
                db._save_settings_kv(dict(self.SETTINGS))

    def test_api_keys_and_session_secret_are_encrypted(self):
        with patch('crypto._get_fernet', return_value=Fernet(Fernet.generate_key())):
            enc = crypto.encrypt_settings(self.SETTINGS, strict=True)
            self.assertTrue(enc['api_keys'][0]['key'].startswith('enc:'))
            self.assertTrue(enc['esb']['token'].startswith('enc:'))
            self.assertTrue(enc['esb']['url'].startswith('enc:'))
            self.assertTrue(enc['_secret_key'].startswith('enc:'))
            self.assertEqual(crypto.decrypt_settings(enc), self.SETTINGS)
            empty_esb = {'esb': {'token': 'esbtok', 'url': ''}}
            self.assertEqual(crypto.decrypt_settings(crypto.encrypt_settings(empty_esb, strict=True)), empty_esb)

    def test_invalid_env_key_has_no_db_fallback(self):
        with patch.dict(os.environ, {'OLT_ENCRYPT_KEY': 'not-a-fernet-key'}), \
             patch('db.get_db', side_effect=AssertionError('ключ из БД использоваться не должен')):
            self.assertIsNone(crypto._get_fernet_uncached())

    def test_sqlite_import_encrypts_before_insert_and_skips_existing_settings(self):
        import json
        import tempfile
        from contextlib import closing
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp, \
             patch('db.DB_PATH', str(Path(tmp) / 'import.db')), \
             patch('config.SETTINGS_FILE', str(Path(tmp) / 'settings.json')), \
             patch.dict(os.environ, {'OLT_ENCRYPT_KEY': ''}), \
             patch('crypto._fernet_cache', None), patch('crypto._fernet_source', None):
            Path(tmp, 'settings.json').write_text(json.dumps(self.SETTINGS), encoding='utf-8')
            db.init_db()

            def rows():
                with closing(db._connect_sqlite()) as conn:
                    return dict(conn.execute('SELECT key, value FROM app_settings'))

            db.migrate_db()
            self.assertNotIn('main', rows())
            os.environ['OLT_ENCRYPT_KEY'] = Fernet.generate_key().decode()
            db.migrate_db()
            stored = json.loads(rows()['main'])
            self.assertTrue(stored['olts'][0]['password'].startswith('enc:'))
            self.assertEqual(crypto.decrypt_settings(stored), self.SETTINGS)
            with closing(db._connect_sqlite()) as conn:
                conn.execute("DELETE FROM app_settings WHERE key='main'")
                conn.execute("INSERT INTO app_settings (key, value) VALUES ('olts', '[]')")
                conn.commit()
            db.migrate_db()
            self.assertNotIn('main', rows())


class MiscTests(unittest.TestCase):
    def test_fetchall_in_chunks(self):
        calls = []

        def fake(conn, sql, params=()):
            calls.append((sql.count('?'), len(params)))
            return [{'v': p} for p in params]

        with patch('db.fetchall', side_effect=fake):
            rows = db.fetchall_in(None, 'SELECT v FROM t WHERE v IN ({ph})', range(1201))
        self.assertEqual(len(rows), 1201)
        self.assertEqual(calls, [(500, 500), (500, 500), (201, 201)])
        with patch('db.fetchall') as f:
            self.assertEqual(db.fetchall_in(None, 'x {ph}', []), [])
            f.assert_not_called()

    def test_utcnow_is_naive_utc_without_deprecation(self):
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            now = utcnow()
        self.assertIsNone(now.tzinfo)
        delta = abs(now - datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None))
        self.assertLess(delta.total_seconds(), 5)

    def test_users_cache_invalidated_on_save(self):
        db._invalidate_users_cache()
        with db._users_cache_lock:
            db._users_cache = (db._time.monotonic(), {'ghost': {}})
        self.assertIn('ghost', db.load_users())
        db._invalidate_users_cache()
        self.assertIsNone(db._users_cache)

    def test_load_dotenv_reads_file_without_overwriting_env(self):
        import tempfile
        from envutil import load_dotenv
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False, encoding='utf-8') as f:
            f.write('# comment\n'
                    'OLT_TEST_DOTENV_A=from_file\n'
                    'OLT_TEST_DOTENV_B="quoted value"\n'
                    'export OLT_TEST_DOTENV_C=\'single\'\n'
                    'OLT_TEST_DOTENV_EMPTY=\n'
                    'OLT_TEST_DOTENV_EXIST=from_file\n')
            env_path = f.name
        try:
            with patch.dict(os.environ, {'OLT_TEST_DOTENV_EXIST': 'already', 'OLT_SKIP_DOTENV': '0'}):
                load_dotenv(env_path)
                self.assertEqual(os.environ.get('OLT_TEST_DOTENV_A'), 'from_file')
                self.assertEqual(os.environ.get('OLT_TEST_DOTENV_B'), 'quoted value')
                self.assertEqual(os.environ.get('OLT_TEST_DOTENV_C'), 'single')
                self.assertNotIn('OLT_TEST_DOTENV_EMPTY', os.environ)
                self.assertEqual(os.environ.get('OLT_TEST_DOTENV_EXIST'), 'already')
        finally:
            os.unlink(env_path)

    def test_monitor_route_redirects_and_tab_has_bras_probe_and_default_bad(self):
        with patch('auth.load_users', return_value={'u': {'password': '', 'role': 'user', 'prefs': {}}}):
            client = _make_app().test_client()
            with client.session_transaction() as s:
                s['user'] = 'u'
                s['role'] = 'user'
            r = client.get('/monitor')
            self.assertEqual(r.status_code, 302)
            self.assertTrue(r.headers['Location'].endswith('/?module=mon'))
            idx = client.get('/')
            self.assertEqual(idx.status_code, 200)
            html = idx.get_data(as_text=True)
            self.assertIn('id="mon-bad" checked', html)
            self.assertIn('id="mon-probe"', html)
            self.assertIn('id="mon-bras-tbody"', html)


class AuditFixesTests(unittest.TestCase):
    def test_settings_masks_zabbix_api_token_and_esb_token_for_user(self):
        from routes.settings import settings_bp
        app = Flask(__name__)
        app.secret_key = 't'
        app.register_blueprint(settings_bp)
        client = app.test_client()
        with client.session_transaction() as s:
            s['user'] = 'bob'
        fake_settings = {
            'olts': [], 'bras': [], 'olt_credentials': {}, 'api_keys': [{'name': 'k', 'key': 'secret'}],
            'esb': {'token': 'esb-secret', 'url': 'https://esb.example.com/webhook/secret'},
            'zabbix': {'token': 'z-tok', 'api_token': 'z-api-tok'},
        }
        with patch('routes.settings.load_settings', return_value=fake_settings), \
             patch('db.load_users', return_value={'bob': {'role': 'user', 'password': ''}}):
            r = client.get('/api/settings')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json['esb']['token'], '***')
        self.assertEqual(r.json['esb']['url'], '***')
        self.assertEqual(r.json['zabbix']['token'], '***')
        self.assertEqual(r.json['zabbix']['api_token'], '***')
        self.assertNotIn('api_keys', r.json)

    def test_esb_base_url_from_settings_and_ui_field(self):
        from routes import esb
        with patch('db.load_settings', return_value={'esb': {'url': 'https://esb.example.com/hook/'}}):
            self.assertEqual(esb._get_esb_base(), 'https://esb.example.com/hook')
        with patch('db.load_settings', return_value={'esb': {'url': ''}}), \
             patch.object(esb, '_ESB_DEFAULT', 'https://env.example.com/hook/'):
            self.assertEqual(esb._get_esb_base(), 'https://env.example.com/hook')
        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), 'templates', 'index.html'),
                  encoding='utf-8') as f:
            html = f.read()
        self.assertIn('id="c-esb-url"', html)

    def test_socketio_requires_authenticated_session(self):
        import app as appmod
        with patch('auth.load_users', return_value={'bob': {'role': 'user', 'password': '', 'prefs': {}}}):
            flask_app = _make_app()
            sio_client_unauth = appmod.socketio.test_client(flask_app)
            self.assertFalse(sio_client_unauth.is_connected())

            http_client = flask_app.test_client()
            with http_client.session_transaction() as s:
                s['user'] = 'bob'
                s['role'] = 'user'
            sio_client_auth = appmod.socketio.test_client(flask_app, flask_test_client=http_client)
            self.assertTrue(sio_client_auth.is_connected())
            sio_client_auth.disconnect()

    def test_duplicates_delete_validates_iface_and_checks_olt_errors(self):
        from routes.oxidized import oxidized_bp
        from parsers import OltOutputError
        app = Flask(__name__)
        app.secret_key = 't'
        app.register_blueprint(oxidized_bp)
        client = app.test_client()
        with client.session_transaction() as s:
            s['user'] = 'adm'
        cfg = {'name': 'OLT1', 'host': '192.0.2.10', 'vendor': 'zte', 'prompt': '#',
               'cmds': {'conf_t': 'conf t', 'write': 'write'}}

        with patch('olt_driver.get_olt_config', return_value=cfg), \
             patch('olt_driver.olt_run_write') as wr:
            r_bad = client.post('/api/oxidized/duplicates/delete', json={
                'items': [{'olt_name': 'OLT1', 'onu_iface': 'gpon-onu_1/1/1\nreload:1'}]
            })
        self.assertEqual(r_bad.status_code, 200)
        self.assertEqual(r_bad.json['ok'], 0)
        self.assertEqual(r_bad.json['results'][0]['error'], 'bad format')
        wr.assert_not_called()

        with patch('olt_driver.get_olt_config', return_value=cfg), \
             patch('olt_driver.olt_run_write', side_effect=OltOutputError('%Error bad')), \
             patch('db.execute') as db_exec:
            r_fail = client.post('/api/oxidized/duplicates/delete', json={
                'items': [{'olt_name': 'OLT1', 'onu_iface': 'gpon-onu_1/1/1:5'}]
            })
        self.assertEqual(r_fail.status_code, 200)
        self.assertEqual(r_fail.json['ok'], 0)
        self.assertEqual(r_fail.json['failed'], 1)
        db_exec.assert_not_called()

    def test_telegram_empty_export_preserves_since_id(self):
        import io
        from telegram_parser import parse_telegram
        buf = io.StringIO('{"messages": []}')
        result, max_id = parse_telegram(buf, since_id=37)
        self.assertEqual(result, {})
        self.assertEqual(max_id, 37)

    @staticmethod
    def _esb_client():
        from routes.esb import esb_bp, _mem, _mem_lock
        app = Flask(__name__)
        app.secret_key = 't'
        app.register_blueprint(esb_bp)
        client = app.test_client()
        with client.session_transaction() as s:
            s['user'] = 'bob'
        with _mem_lock:
            _mem.clear()
        return client, _mem, _mem_lock

    @staticmethod
    def _esb_resp(payload: bytes):
        class _Resp:
            def read(self):
                return payload
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
        return _Resp()

    def test_esb_failure_returns_502_and_does_not_negative_cache(self):
        client, _mem, _mem_lock = self._esb_client()
        with patch('routes.esb._get_esb_token', return_value='tok'), \
             patch('routes.esb._get_esb_base', return_value='https://esb.example.com/hook'), \
             patch('routes.esb.safe_urlopen', side_effect=TimeoutError('esb down')):
            r = client.get('/api/esb/search?q=abon1')
        self.assertEqual(r.status_code, 502)
        with _mem_lock:
            self.assertNotIn(('neg', 'abon1'), _mem)

    def test_esb_empty_200_body_and_invalid_json_handling(self):
        db.init_db()
        client, _mem, _mem_lock = self._esb_client()

        def fake_empty_then_pppoe(req, timeout=10):
            if 'lklogin=' in req.full_url:
                return self._esb_resp(b'')
            return self._esb_resp(b'[{"onusn":"ZTEG12345678","olt":"OLT1","User_Name":"abon_pppoe"}]')

        with patch('routes.esb._get_esb_token', return_value='tok'), \
             patch('routes.esb._get_esb_base', return_value='https://esb.example.com/hook'), \
             patch('routes.esb.safe_urlopen', side_effect=fake_empty_then_pppoe):
            r = client.get('/api/esb/search?q=abon_pppoe&force=1')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json['found'])
        self.assertEqual(r.json['data']['onusn'], 'ZTEG12345678')
        self.assertEqual(r.json['data']['_search_type'], 'pppoelogin')

        with patch('routes.esb._get_esb_token', return_value='tok'), \
             patch('routes.esb._get_esb_base', return_value='https://esb.example.com/hook'), \
             patch('routes.esb.safe_urlopen', side_effect=lambda req, timeout=10: self._esb_resp(b' \r\n\t ')):
            r_miss = client.get('/api/esb/search?q=missing_user&force=1')
        self.assertEqual(r_miss.status_code, 200)
        self.assertFalse(r_miss.json['found'])
        self.assertIn('нет записи', r_miss.json['hint'])
        self.assertNotIn('доступность ESB', r_miss.json['hint'])
        with patch('routes.esb._get_esb_token', return_value='tok'), \
             patch('routes.esb.safe_urlopen', side_effect=AssertionError('should hit neg cache')):
            r_neg_cached = client.get('/api/esb/search?q=missing_user')
        self.assertEqual(r_neg_cached.status_code, 200)
        self.assertFalse(r_neg_cached.json['found'])
        self.assertTrue(r_neg_cached.json['cached'])
        self.assertIn('Повторить без кэша', r_neg_cached.json['hint'])

        with patch('routes.esb._get_esb_token', return_value='tok'), \
             patch('routes.esb._get_esb_base', return_value='https://esb.example.com/hook'), \
             patch('routes.esb.safe_urlopen', side_effect=lambda req, timeout=10: self._esb_resp(b'<html>Bad Gateway</html>')):
            r_bad = client.get('/api/esb/search?q=bad_json_user&force=1')
        self.assertEqual(r_bad.status_code, 502)
        self.assertIn('Bad Gateway', r_bad.json['error'])
        with _mem_lock:
            self.assertNotIn(('neg', 'bad_json_user'), _mem)

        # Numeric lklogin differing from User_Name (PPPoE) works and populates list cache
        with patch('routes.esb._get_esb_token', return_value='tok'), \
             patch('routes.esb._get_esb_base', return_value='https://esb.example.com/hook'), \
             patch('routes.esb.safe_urlopen', side_effect=lambda req, timeout=10: self._esb_resp(
                 b'[{"account_id":99990001,"uid":11112222,"User_Name":"33334444","port":"1/2/1","olt":"OLT1","llid":"18","onusn":"ZTEG00001111"}]'
             )):
            r_lk = client.get('/api/esb/search?q=11112222&force=1')
        self.assertEqual(r_lk.status_code, 200)
        self.assertTrue(r_lk.json['found'])
        self.assertEqual(r_lk.json['data']['User_Name'], '33334444')
        with patch('routes.esb._get_esb_token', return_value='tok'), \
             patch('routes.esb.safe_urlopen', side_effect=AssertionError('should hit cache')):
            r_cached = client.get('/api/esb/search?q=11112222')
        self.assertEqual(r_cached.status_code, 200)
        self.assertTrue(r_cached.json['found'])
        self.assertTrue(r_cached.json['cached'])

    def test_esb_http_500_on_lklogin_falls_back_to_pppoelogin(self):
        import io
        db.init_db()
        client, _mem, _mem_lock = self._esb_client()

        def http500_then(payload: bytes):
            def _open(req, timeout=10):
                if 'lklogin=' in req.full_url:
                    raise urllib.error.HTTPError(
                        req.full_url, 500, 'Internal Server Error', {},
                        io.BytesIO(b'{"message":"Workflow execution failed"}')
                    )
                return self._esb_resp(payload)
            return _open

        with patch('routes.esb._get_esb_token', return_value='tok'), \
             patch('routes.esb._get_esb_base', return_value='https://esb.example.com/hook'), \
             patch('routes.esb.safe_urlopen', side_effect=http500_then(
                 b'[{"onusn":"ZTEG00002222","olt":"OLT1","User_Name":"pppoe_fallback"}]'
             )):
            r = client.get('/api/esb/search?q=pppoe_fallback&force=1')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json['found'])
        self.assertEqual(r.json['data']['_search_type'], 'pppoelogin')

        with _mem_lock:
            _mem.clear()
        with patch('routes.esb._get_esb_token', return_value='tok'), \
             patch('routes.esb._get_esb_base', return_value='https://esb.example.com/hook'), \
             patch('routes.esb.safe_urlopen', side_effect=http500_then(b'')):
            r_err = client.get('/api/esb/search?q=missing_after_500&force=1')
        self.assertEqual(r_err.status_code, 502)
        self.assertIn('Workflow execution failed', r_err.json['error'])
        with _mem_lock:
            self.assertNotIn(('neg', 'missing_after_500'), _mem)

    def test_load_settings_does_not_cache_defaults_on_db_error(self):
        db.invalidate_settings_cache()
        with patch('db.db_conn', side_effect=RuntimeError('db down')):
            snap, ver = db.load_settings_with_version()
        self.assertIn('olts', snap)
        self.assertIsNone(db._settings_cache)

    def test_save_setting_key_updates_only_one_key(self):
        db.init_db()
        db.save_settings({'olts': [{'name': 'OLT1'}], 'tg_last_msg_id': 10})
        db.save_setting_key('tg_last_msg_id', 42)
        loaded = db.load_settings()
        self.assertEqual(loaded['tg_last_msg_id'], 42)
        self.assertEqual(loaded['olts'], [{'name': 'OLT1'}])

    def test_incident_rca_handles_cyclic_topology(self):
        import incident_rca
        topo = {
            'olts': {'OLT1': {'uplink': 'SW1'}, 'OLT2': {'uplink': 'SW1'}},
            'switches': {
                'SW1': {'ip': '192.0.2.1', 'parent': 'SW2'},
                'SW2': {'ip': '192.0.2.2', 'parent': 'SW1'},
            },
        }
        cfg = {'rca_window_min': 15, 'rca_port_min': 3, 'rca_olt_min': 2, 'topology': topo}
        roots = [
            {'id': 1, 'olt': 'OLT1', 'port': '', 'scope': 'olt', 'cause_tag': 'olt_unreachable', 'olt_reach': 'down'},
            {'id': 2, 'olt': 'OLT2', 'port': '', 'scope': 'olt', 'cause_tag': 'olt_unreachable', 'olt_reach': 'down'},
        ]
        applied = []
        with patch('incidents.cfg', return_value=cfg), \
             patch('incident_rca.db_conn', return_value=unittest.mock.MagicMock()), \
             patch('incident_rca.fetchall', return_value=roots), \
             patch('incident_rca._recheck_switch_masters', return_value=[]), \
             patch('incident_rca._alive', return_value=False), \
             patch('incident_rca._switch_evidence', return_value={}), \
             patch('incident_rca._apply', side_effect=lambda plan, *a: applied.append(plan) or [10]):
            res = incident_rca.run_rca()
        self.assertEqual(res, [10])
        self.assertEqual(len(applied[0]), 1)
        self.assertEqual(set(applied[0][0]['members']), {1, 2})

    def test_migrations_reverse_lookup_batches_queries(self):
        from routes.migrations import mig_bp
        app = Flask(__name__)
        app.secret_key = 't'
        app.register_blueprint(mig_bp)
        client = app.test_client()
        with client.session_transaction() as s:
            s['user'] = 'bob'
        db.init_db()
        with db.db_conn() as conn:
            db.execute(conn, 'DELETE FROM registrations')
            db.execute(conn, 'DELETE FROM migrations')
            db.execute(conn,
                "INSERT INTO registrations (timestamp, sn, olt, onu_iface, onu_type, vlan, operator) "
                "VALUES ('2026-12-01 10:00:00', 'ZTEG11111111', 'OLT1', 'gpon-onu_1/1/1:1', 'F660', '100', 'op')")
            db.execute(conn,
                "INSERT INTO migrations (timestamp, sn, source_olt, source_port, target_olt, target_port, operator, notes) "
                "VALUES ('2026-12-02 10:00:00', 'ZTEG11111111', 'OLT1', 'gpon-onu_1/1/1:1', 'OLT2', 'gpon-onu_1/1/2:3', 'op', '')")
        r = client.get('/api/migrations/reverse?olt=OLT1&port=gpon-olt_1/1/1')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json['found'], 1)
        res0 = r.json['results'][0]
        self.assertEqual(res0['sn'], 'ZTEG11111111')
        self.assertEqual(res0['last_event'], 'migration')
        self.assertEqual(len(res0['history']), 2)


if __name__ == '__main__':
    unittest.main()


class BootstrapAdminTests(unittest.TestCase):
    def test_empty_db_requires_explicit_password(self):
        with patch('db.fetchone', return_value={'n': 0}), \
             patch('db.db_conn'), patch('db.execute') as execute, \
             patch.dict(os.environ, {'OLT_INITIAL_ADMIN_PASSWORD': ''}):
            db.ensure_default_users()
            execute.assert_not_called()

    def test_bootstrap_does_not_overwrite_existing_users(self):
        with patch('db.fetchone', return_value={'n': 1}), \
             patch('db.db_conn'), patch('db.execute') as execute, \
             patch.dict(os.environ, {'OLT_INITIAL_ADMIN_PASSWORD': 'long-test-password'}):
            db.ensure_default_users()
            execute.assert_not_called()

    def test_bootstrap_hashes_configured_password(self):
        from werkzeug.security import check_password_hash
        with patch('db.fetchone', return_value={'n': 0}), \
             patch('db.db_conn'), patch('db.execute') as execute, \
             patch.dict(os.environ, {'OLT_INITIAL_ADMIN_PASSWORD': 'long-test-password'}):
            db.ensure_default_users()
            args = execute.call_args.args[2]
            self.assertEqual(args[0], 'admin')
            self.assertTrue(check_password_hash(args[1], 'long-test-password'))


class SecurityHardeningRegressionTests(unittest.TestCase):
    def test_save_setting_key_encrypts_olt_passwords_and_blocks_internal_keys(self):
        written = {}

        def fake_exec(_conn, _sql, params):
            written[params[0]] = params[1]

        with patch('crypto._get_fernet', return_value=Fernet(Fernet.generate_key())), \
             patch('db.db_conn'), patch('db.execute', side_effect=fake_exec), \
             patch('cluster_state.bump_epoch', return_value=None):
            db.save_setting_key('olts', [{'name': 'OLT1', 'host': '10.0.0.1', 'password': 'secret-pw'}])
        import json as _json
        stored = _json.loads(written['olts'])
        self.assertTrue(stored[0]['password'].startswith('enc:'))
        for bad_key in ('db', 'main', '_enc_key', '_enc_key_sha256'):
            with self.assertRaises(ValueError):
                db.save_setting_key(bad_key, 'x')

    def test_cli_safe_blocks_abbreviations_and_do(self):
        for bad in ('ex', 'exi', 'en', 'ena', 'wr', 'rel', 'do reload', 'int gpon-olt_1/1/1', 'inte gpon-onu_1/1/1:1'):
            with self.assertRaises(UnsafeCommand, msg=bad):
                check_cli_line(bad)
        self.assertEqual(check_cli_line('interface eth eth_0/1 speed auto'), 'interface eth eth_0/1 speed auto')

    def test_login_rate_limit_enforces_full_block_duration(self):
        auth._login_attempts.clear()
        auth._login_blocked_until.clear()
        base = 10000.0
        with patch('cluster_state.check_sliding_rate_limit', return_value=None):
            with patch('auth.time.time', return_value=base):
                for _ in range(auth.LOGIN_MAX_ATTEMPTS):
                    ok, _ = auth._check_rate_limit('192.0.2.50')
                    self.assertTrue(ok)
                ok, retry = auth._check_rate_limit('192.0.2.50')
                self.assertFalse(ok)
                self.assertGreater(retry, 300)
            # Past LOGIN_WINDOW_SEC (300s) but still inside LOGIN_BLOCK_SEC (600s)
            with patch('auth.time.time', return_value=base + auth.LOGIN_WINDOW_SEC + 50):
                ok, retry = auth._check_rate_limit('192.0.2.50')
                self.assertFalse(ok)
                self.assertGreater(retry, 0)
        auth._login_attempts.clear()
        auth._login_blocked_until.clear()

    def test_vlogs_run_query_blocks_loopback_ssrf(self):
        import incident_vlogs
        with self.assertRaises(ValueError):
            incident_vlogs.run_query({'vlogs_url': 'http://127.0.0.1:9428'}, '*', '2026-01-01 00:00:00', '2026-01-01 00:05:00')

    def test_rotation_update_rows_stores_fingerprint_never_plaintext_key(self):
        from tools import rotate_olt_secrets as rot
        executed = []

        class _Cur:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def execute(self, sql, params=()):
                executed.append((sql, params))

        class _Conn:
            def cursor(self): return _Cur()

        new_key = Fernet.generate_key().decode('ascii')
        old_values = rot.update_rows(_Conn(), {'olts': []}, {'olts': '[]', '_enc_key': 'legacy-key'}, False, new_key)
        self.assertEqual(old_values['_enc_key'], 'legacy-key')
        for sql, params in executed:
            self.assertNotIn(new_key, str(params))
        self.assertTrue(any(rot.DB_KEY_MARKER_KEY in str(params) and rot.key_fingerprint(new_key) in str(params) for _, params in executed))
        self.assertTrue(any("DELETE FROM app_settings WHERE `key`='_enc_key'" in sql for sql, _ in executed))
        self.assertEqual(rot.classify_recovery_state(new_key, rot.key_fingerprint(new_key), 'old', 'legacy-key'), 'new')
