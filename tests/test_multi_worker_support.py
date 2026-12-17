"""Tests for safe multi-worker Gunicorn support under OLT_CONNECTION_OWNER=service."""
from __future__ import annotations

import tests  # noqa: F401  (hermetic test environment)

import asyncio
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app as appmod
import auth
import cluster_state
import db
import olt_connection_service as ocs
import olt_driver
import socket_access
from olt_rpc.adapter import OltReadOnlyRpcAdapter
from olt_rpc.server import ALLOWED_METHODS, RpcServer
from olt_service.ownership import assert_multiworker_configuration_valid, configured_gunicorn_workers


class _FakeRedis:
    """Minimal in-memory Redis stand-in for multi-worker tests."""

    def __init__(self):
        self.kv: dict[str, tuple[str, float | None]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.published: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def _prune(self, key: str):
        item = self.kv.get(key)
        if item and item[1] is not None and time.time() >= item[1]:
            self.kv.pop(key, None)

    def get(self, key: str):
        with self._lock:
            self._prune(key)
            item = self.kv.get(key)
            return item[0] if item else None

    def incr(self, key: str) -> int:
        with self._lock:
            self._prune(key)
            cur = int(self.kv[key][0]) if key in self.kv else 0
            nxt = cur + 1
            exp = self.kv[key][1] if key in self.kv else None
            self.kv[key] = (str(nxt), exp)
            return nxt

    def set(self, key: str, val: str, nx: bool = False, ex: int | None = None) -> bool:
        with self._lock:
            self._prune(key)
            if nx and key in self.kv:
                return False
            exp = (time.time() + ex) if ex else None
            self.kv[key] = (str(val), exp)
            return True

    def delete(self, *keys: str) -> int:
        with self._lock:
            deleted = 0
            for k in keys:
                if k in self.kv:
                    del self.kv[k]
                    deleted += 1
                if k in self.zsets:
                    del self.zsets[k]
                    deleted += 1
            return deleted

    def publish(self, channel: str, msg: str) -> int:
        with self._lock:
            self.published.append((channel, msg))
            return 1

    def eval(self, script: str, numkeys: int, *args):
        keys = args[:numkeys]
        argv = args[numkeys:]
        if "zremrangebyscore" in script:
            rl_key, blk_key = keys[0], keys[1]
            now = float(argv[0])
            window = float(argv[1])
            limit = int(argv[2])
            block_sec = int(argv[3])
            member = argv[4]
            with self._lock:
                if block_sec > 0:
                    self._prune(blk_key)
                    blk = self.kv.get(blk_key)
                    if blk and blk[1] is not None:
                        return [0, max(1, int(blk[1] - time.time()))]
                zs = self.zsets.setdefault(rl_key, {})
                for m, sc in list(zs.items()):
                    if sc <= now - window:
                        del zs[m]
                if len(zs) >= limit:
                    oldest_ts = min(zs.values()) if zs else now
                    span = block_sec if block_sec > 0 else window
                    retry = max(1, int(span - (now - oldest_ts)))
                    if block_sec > 0:
                        self.kv[blk_key] = ("1", time.time() + retry)
                    return [0, retry]
                zs[member] = now
                return [1, 0]
        if "ARGV[1]" in script and numkeys == 1 and len(argv) == 1 and "ttl" not in script:
            key, token = keys[0], argv[0]
            with self._lock:
                self._prune(key)
                item = self.kv.get(key)
                if item and item[0] == token:
                    del self.kv[key]
                    return 1
                return 0
        if "ttl" in script and numkeys == 1:
            key, ttl_sec = keys[0], int(argv[0])
            with self._lock:
                self._prune(key)
                if key not in self.kv:
                    self.kv[key] = ("1", time.time() + ttl_sec)
                    return [1, 0]
                item = self.kv[key]
                rem = max(1, int((item[1] or time.time()) - time.time()))
                return [0, rem]
        raise AssertionError("unexpected Lua script")


class MultiWorkerGuardAndPoolTests(unittest.TestCase):
    def test_multiworker_guard_requires_service_mariadb_and_redis(self):
        # Single worker stays valid in all legacy/Podman/SQLite configurations
        assert_multiworker_configuration_valid({"OLT_CONNECTION_OWNER": "flask"}, db_backend="sqlite")
        self.assertEqual(configured_gunicorn_workers({}), 1)

        with self.assertRaisesRegex(RuntimeError, "OLT_CONNECTION_OWNER=service"):
            assert_multiworker_configuration_valid(
                {"GUNICORN_WORKERS": "2", "OLT_CONNECTION_OWNER": "flask"},
                db_backend="mariadb",
            )

        with self.assertRaisesRegex(RuntimeError, "MariaDB"):
            assert_multiworker_configuration_valid(
                {"GUNICORN_WORKERS": "2", "OLT_CONNECTION_OWNER": "service"},
                db_backend="sqlite",
            )

        with self.assertRaisesRegex(RuntimeError, "Redis"):
            assert_multiworker_configuration_valid(
                {"GUNICORN_WORKERS": "2", "OLT_CONNECTION_OWNER": "service"},
                db_backend="mariadb",
            )

        # Service process itself is exempt from web-worker check
        assert_multiworker_configuration_valid(
            {"GUNICORN_WORKERS": "4", "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "service"},
            db_backend="sqlite",
        )

        # Valid multi-worker Flask env passes cleanly
        assert_multiworker_configuration_valid(
            {
                "GUNICORN_WORKERS": "4",
                "OLT_CONNECTION_OWNER": "service",
                "OLT_CONNECTION_PROCESS": "flask",
                "OLT_REDIS_STREAM_URL": "redis://127.0.0.1:6379/2",
                "OLT_SOCKETIO_REDIS_URL": "redis://127.0.0.1:6379/1",
            },
            db_backend="mariadb",
        )

    def test_db_pool_size_scales_safely_with_workers(self):
        with patch.dict(os.environ, {"GUNICORN_WORKERS": "1"}, clear=False):
            os.environ.pop("OLT_DB_POOL_SIZE", None)
            self.assertEqual(db._configured_pool_max(), 16)
        with patch.dict(os.environ, {"GUNICORN_WORKERS": "4"}, clear=False):
            os.environ.pop("OLT_DB_POOL_SIZE", None)
            self.assertEqual(db._configured_pool_max(), 12)
        with patch.dict(os.environ, {"GUNICORN_WORKERS": "8"}, clear=False):
            os.environ.pop("OLT_DB_POOL_SIZE", None)
            self.assertEqual(db._configured_pool_max(), 6)
        with patch.dict(os.environ, {"OLT_DB_POOL_SIZE": "10"}, clear=False):
            self.assertEqual(db._configured_pool_max(), 10)

        with patch.dict(os.environ, {"GUNICORN_WORKERS": "2", "OLT_CONNECTION_OWNER": "flask"}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "OLT_CONNECTION_OWNER=service"):
                appmod.create_app()


class MultiWorkerRedisStateTests(unittest.TestCase):
    def setUp(self):
        self.fake = _FakeRedis()

    def tearDown(self):
        from routes import esb as esb_mod
        with socket_access.lock:
            socket_access.clients.clear()
        with db._settings_lock:
            db._settings_cache = None
            db._settings_epoch_seen = None
        with db._users_cache_lock:
            db._users_cache = None
            db._users_epoch_seen = None
        with esb_mod._mem_lock:
            esb_mod._mem.clear()
            esb_mod._mem_epoch = None

    def test_settings_and_users_and_esb_epochs_sync_across_workers(self):
        with patch("cluster_state.get_redis", return_value=self.fake):
            # Simulate Worker 1 caching settings v0, then another worker bumping epoch
            with db._settings_lock:
                db._settings_cache = {"olts": [{"name": "OLD"}]}
                db._settings_epoch_seen = 0
                old_ver = db._settings_version

            self.assertEqual(cluster_state.bump_epoch("settings"), 1)
            # Local settings_version() detects remote bump immediately (invalidating olt_driver cache)
            self.assertGreater(db.settings_version(), old_ver)
            self.assertIsNone(db._settings_cache)

            # Users cache respects remote epoch even within 3s TTL window
            with db._users_cache_lock:
                db._users_cache = (time.monotonic(), {"u1": {"role": "user", "password": "", "prefs": {}}})
                db._users_epoch_seen = 0
            self.assertEqual(cluster_state.bump_epoch("users"), 1)
            with patch("db.db_conn") as mock_db:
                mock_db.return_value.__enter__.return_value = Mock()
                with patch("db.fetchall", return_value=[{"username": "u2", "password": "h", "role": "admin", "prefs": "{}"}]):
                    users = db.load_users()
            self.assertIn("u2", users)
            self.assertNotIn("u1", users)

            # ESB _mem clears automatically when another worker bumps 'esb' epoch
            from routes import esb as esb_mod
            with esb_mod._mem_lock:
                esb_mod._mem.clear()
                esb_mod._mem_epoch = 0
                esb_mod._mem[("one", "sub1")] = (time.monotonic() + 60, {"User_Name": "sub1"})
            self.assertIsNotNone(esb_mod._mem_get("one", "sub1"))
            self.assertEqual(cluster_state.bump_epoch("esb"), 1)
            self.assertIsNone(esb_mod._mem_get("one", "sub1"))

    def test_shared_rate_limits_cooldown_and_telegram_lock_via_redis(self):
        with patch("cluster_state.get_redis", return_value=self.fake):
            # API rate limit shares bucket across callers
            for _ in range(3):
                res = cluster_state.check_sliding_rate_limit("api:ip1", 3, 60)
                self.assertTrue(res[0])
            self.assertFalse(cluster_state.check_sliding_rate_limit("api:ip1", 3, 60)[0])

            # Login brute-force limiter shares attempts and block window
            for _ in range(10):
                ok, _ = auth._check_rate_limit("198.51.100.5")
                self.assertTrue(ok)
            ok, retry = auth._check_rate_limit("198.51.100.5")
            self.assertFalse(ok)
            self.assertGreater(retry, 0)
            auth._clear_rate_limit("198.51.100.5")
            self.assertTrue(auth._check_rate_limit("198.51.100.5")[0])

            # register-auto cooldown shared atomically
            self.assertEqual(cluster_state.claim_cooldown("reg_auto:OLT1:ZTEG1", 300), (True, 0))
            blocked, ttl = cluster_state.claim_cooldown("reg_auto:OLT1:ZTEG1", 300)
            self.assertFalse(blocked)
            self.assertGreater(ttl, 0)
            cluster_state.release_cooldown("reg_auto:OLT1:ZTEG1")
            self.assertEqual(cluster_state.claim_cooldown("reg_auto:OLT1:ZTEG1", 300), (True, 0))

            # telegram_import distributed lock rejects concurrent worker
            ok1, tok1 = cluster_state.try_dist_lock("telegram_import", ttl_sec=600)
            self.assertTrue(ok1)
            ok2, tok2 = cluster_state.try_dist_lock("telegram_import", ttl_sec=600)
            self.assertFalse(ok2)
            self.assertIsNone(tok2)
            cluster_state.release_dist_lock("telegram_import", tok1)
            ok3, tok3 = cluster_state.try_dist_lock("telegram_import", ttl_sec=600)
            self.assertTrue(ok3)
            cluster_state.release_dist_lock("telegram_import", tok3)

    def test_socket_revocation_publishes_even_when_local_clients_empty(self):
        fake_sio = Mock()
        fake_sio.server = Mock()
        with patch("cluster_state.get_redis", return_value=self.fake), \
             patch("app.socketio", fake_sio):
            with socket_access.lock:
                socket_access.clients.clear()
            auth._revoke_sockets("alice")
        self.assertEqual(len(self.fake.published), 1)
        ch, raw = self.fake.published[0]
        self.assertEqual(ch, cluster_state._CONTROL_CHANNEL)
        self.assertIn("alice", raw)
        fake_sio.server.disconnect.assert_not_called()

        # Local worker disconnects its own matching sids
        with socket_access.lock:
            socket_access.clients["sid-1"] = "alice"
            socket_access.clients["sid-2"] = "bob"
        socket_access.revoke_local_user(fake_sio, "alice")
        fake_sio.server.disconnect.assert_called_once_with("sid-1", namespace="/")
        self.assertNotIn("sid-1", socket_access.clients)
        self.assertIn("sid-2", socket_access.clients)


class OxidizedTimerServiceOwnershipTests(unittest.TestCase):
    @unittest.skipUnless(hasattr(asyncio, "start_unix_server"), "AF_UNIX server requires POSIX")
    def test_oxidized_configure_rpc_roundtrips_and_skips_flask_timer(self):
        cfg = {
            "olts": [], "bras": [], "olt_credentials": {},
            "oxidized": {"auto_sync": True, "url": "https://oxd.example.com", "auto_sync_interval": 1800},
        }
        service_cm = Mock()
        handlers = ocs.build_handlers(service_cm)
        self.assertIn("oxidized.configure", handlers)
        self.assertIn("oxidized.configure", ALLOWED_METHODS)

        token = "x" * 40
        with tempfile.TemporaryDirectory(prefix="toxd_") as tmp:
            sock_path = str(Path(tmp) / "rpc.sock")
            stop_box: dict = {}
            ready = threading.Event()

            def run_server():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                stop_ev = asyncio.Event()
                stop_box["loop"] = loop
                stop_box["stop"] = stop_ev
                srv = RpcServer(sock_path, token, handlers)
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
                with patch("db.load_settings", return_value=cfg):
                    res = OltReadOnlyRpcAdapter(sock_path, token, timeout=5.0).oxidized_configure()
                self.assertEqual(res, {"enabled": True, "interval": 1800})
                service_cm.stop_oxidized_timer.assert_called_once_with()
                service_cm.start_oxidized_timer.assert_called_once_with(1800)
            finally:
                stop_box["loop"].call_soon_threadsafe(stop_box["stop"].set)
                th.join(timeout=5.0)

        # Flask _do_background_init must NOT start oxidized timer in service mode
        captured = {}
        fake_flask_cm = Mock()
        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "service"}, clear=False), \
             patch("app.threading.Thread", side_effect=lambda *, target, **_kw: captured.setdefault("fn", target) and Mock()), \
             patch("db.init_db"), patch("db.migrate_db"), patch("db.ensure_default_users"), \
             patch("incidents.ensure_tables"), patch("incidents.start_background"):
            appmod._do_background_init(fake_flask_cm, lambda: cfg)
            captured["fn"]()
        fake_flask_cm.start_oxidized_timer.assert_not_called()

        # routes/settings.py invokes rpc.oxidized_configure() when oxidized settings change
        from flask import Flask
        from routes.settings import settings_bp
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(settings_bp)
        client = app.test_client()
        old = {**cfg, "oxidized": {"auto_sync": False}}
        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "service", "OLT_RPC_TOKEN": token}), \
             patch("auth.refresh_session", return_value={"role": "admin"}), \
             patch("routes.settings.load_settings", return_value=old), \
             patch("routes.settings.save_settings"), \
             patch("routes.settings.invalidate_settings_cache"), \
             patch("routes.settings.cm.start_oxidized_timer") as local_oxd, \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.oxidized_configure", return_value={"enabled": True}) as rpc_oxd:
            resp = client.post("/api/settings", json=cfg)
        self.assertEqual(resp.status_code, 200)
        rpc_oxd.assert_called_once_with()
        local_oxd.assert_not_called()


class OptionalLiveRedisLuaTests(unittest.TestCase):
    def test_real_redis_lua_scripts_when_available(self):
        url = os.environ.get("OLT_TEST_REDIS_URL", "redis://127.0.0.1:6379/14")
        try:
            import redis
            client = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=0.5, socket_timeout=0.5)
            client.ping()
        except Exception:
            self.skipTest("local Redis server unavailable for optional live Lua smoke test")
        for k in client.keys("oltman:state:*testlua*"):
            client.delete(k)
        with patch.dict(os.environ, {"OLT_REDIS_STATE_URL": url}, clear=False):
            self.assertTrue(cluster_state.check_sliding_rate_limit("testlua_rl", 2, 30)[0])
            self.assertTrue(cluster_state.check_sliding_rate_limit("testlua_rl", 2, 30)[0])
            self.assertFalse(cluster_state.check_sliding_rate_limit("testlua_rl", 2, 30)[0])
            cluster_state.clear_rate_limit("testlua_rl")
            self.assertTrue(cluster_state.check_sliding_rate_limit("testlua_rl", 2, 30)[0])
            cluster_state.clear_rate_limit("testlua_rl")

            self.assertEqual(cluster_state.claim_cooldown("testlua_cd", 60), (True, 0))
            self.assertFalse(cluster_state.claim_cooldown("testlua_cd", 60)[0])
            cluster_state.release_cooldown("testlua_cd")

            ok, tok = cluster_state.try_dist_lock("testlua_lk", ttl_sec=30)
            self.assertTrue(ok and tok)
            self.assertFalse(cluster_state.try_dist_lock("testlua_lk", ttl_sec=30)[0])
            cluster_state.release_dist_lock("testlua_lk", "wrong-token")
            self.assertFalse(cluster_state.try_dist_lock("testlua_lk", ttl_sec=30)[0])
            cluster_state.release_dist_lock("testlua_lk", tok)
            ok2, tok2 = cluster_state.try_dist_lock("testlua_lk", ttl_sec=30)
            self.assertTrue(ok2)
            cluster_state.release_dist_lock("testlua_lk", tok2)


class AdditionalMultiWorkerLocksTests(unittest.TestCase):
    def setUp(self):
        self.fake = _FakeRedis()

    def test_incident_webhook_and_rca_use_dist_locks(self):
        import incidents
        import incident_rca
        with patch("cluster_state.get_redis", return_value=self.fake):
            # Webhook lock held elsewhere -> second caller fails fast when wait_sec exhausted
            self.fake.set("oltman:state:lock:incident_webhook", "other:tok", ex=30)
            with patch.object(cluster_state.time, "monotonic", side_effect=[0.0, 20.0]):
                with cluster_state.dist_lock("incident_webhook", ttl_sec=20, wait_sec=15.0) as ok:
                    self.assertFalse(ok)
            self.fake.delete("oltman:state:lock:incident_webhook")

            seen = []
            real_dist_lock = cluster_state.dist_lock

            def spy_lock(name, **kw):
                seen.append(name)
                return real_dist_lock(name, **kw)

            with patch("cluster_state.dist_lock", side_effect=spy_lock), \
                 patch("incidents._lock"):
                res = incidents.process_webhook({"alerts": []})
            self.assertEqual(res["created"], [])
            self.assertIn("incident_webhook", seen)

            seen.clear()
            with patch("cluster_state.dist_lock", side_effect=spy_lock), \
                 patch("incident_rca._run_rca_locked", return_value=[11]):
                self.assertEqual(incident_rca.run_rca(), [11])
            self.assertEqual(seen, ["incident_rca"])

    def test_secret_and_enc_key_init_use_dist_lock(self):
        seen = []
        real_dist_lock = cluster_state.dist_lock

        def spy_lock(name, **kw):
            seen.append(name)
            return real_dist_lock(name, **kw)

        with patch("cluster_state.get_redis", return_value=self.fake), \
             patch("cluster_state.dist_lock", side_effect=spy_lock), \
             patch.dict(os.environ, {"OLT_SECRET": ""}, clear=False), \
             patch("app._CONFIG_SECRET", ""), \
             patch("db.load_settings", return_value={"_secret_key": "shared-secret"}), \
             patch("db.invalidate_settings_cache"):
            self.assertEqual(appmod._get_or_create_secret(), "shared-secret")
        self.assertIn("secret_key_init", seen)

        seen.clear()
        import crypto
        from cryptography.fernet import Fernet
        fkey = Fernet.generate_key().decode()
        with patch("cluster_state.get_redis", return_value=self.fake), \
             patch("cluster_state.dist_lock", side_effect=spy_lock), \
             patch.dict(os.environ, {"OLT_ENCRYPT_KEY": ""}, clear=False), \
             patch("db.db_conn"), \
             patch("db.fetchone", return_value={"value": fkey}):
            f = crypto._get_fernet_uncached()
            self.assertIsNotNone(f)
        self.assertIn("enc_key_init", seen)

    def test_manual_oxidized_sync_rejects_concurrent_worker(self):
        from flask import Flask
        from routes.oxidized import oxidized_bp
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(oxidized_bp)
        client = app.test_client()
        self.fake.set("oltman:state:lock:oxidized_autosync", "other:worker", ex=600)
        with patch("cluster_state.get_redis", return_value=self.fake), \
             patch("auth.refresh_session", return_value={"role": "admin"}), \
             patch("routes.oxidized._get_cfg", return_value={"url": "https://oxd.example.com"}):
            resp = client.post("/api/oxidized/sync", json={"force": False})
        self.assertEqual(resp.status_code, 409)
