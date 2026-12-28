"""Worker-local shutdown with Flask-SocketIO, without a running OLT or Redis."""
import tests  # noqa: F401

import json
import runpy
import socket
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask
from flask_socketio import SocketIO
from werkzeug.test import Client

import cluster_state


class ShutdownTests(unittest.TestCase):
    def setUp(self):
        self.cfg = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'gunicorn.conf.py'))
        self.app = Flask(__name__)
        self.sio = SocketIO(self.app, async_mode='threading')
        self.stopped = threading.Event()
        self.app.extensions['olt_stop_background'] = lambda remaining: self.stopped.set()
        self.worker = SimpleNamespace(wsgi=self.app, log=Mock(), alive=True,
                                      cfg=SimpleNamespace(graceful_timeout=30),
                                      tpool=ThreadPoolExecutor(2))
        self.cfg['post_worker_init'](self.worker)
        self.addCleanup(self.finish)
        self.client = Client(self.worker.wsgi)

    def finish(self):
        if not self.stopped.is_set():
            self.cfg['worker_exit'](None, self.worker)

    def test_idle_polling_and_pending_poll_do_not_hold_worker(self):
        url = '/socket.io/?EIO=4&transport=polling'
        # Keep heartbeat timers out of the test. The polling GET runs in a
        # real worker thread and must be released by the transport close.
        with patch.object(self.sio.server.eio, 'start_background_task'):
            self.client.get(url)  # No reader to consume CLOSE.
            sid = json.loads(self.client.get(url).data[1:])['sid']
        transport = self.sio.server.eio.sockets[sid]
        polling = threading.Event()
        original_poll = transport.poll

        def poll():
            polling.set()
            return original_poll()

        with patch.object(transport, 'poll', poll):
            future = self.worker.tpool.submit(self.client.get, url + '&sid=' + sid)
            self.assertTrue(polling.wait(2))
            self.worker.alive = False
            self.assertEqual(future.result(2).data, b'1')  # Engine.IO CLOSE
        self.assertEqual(self.client.get(url).status_code, 503)
        self.assertFalse(self.stopped.is_set())
        self.finish()
        self.assertFalse(self.worker.olt_shutdown.thread.is_alive())
        self.assertTrue(self.stopped.is_set())

    def test_silent_websocket_wakes_without_interrupting_http(self):
        ws, http = Mock(), Mock()
        entered = threading.Event()
        closed = threading.Event()
        release = threading.Event()
        ws.shutdown.side_effect = lambda how: closed.set()

        def handle(environ, start):
            if environ['PATH_INFO'] == '/socket.io/':
                entered.set()
                closed.wait(4)
            else:
                release.wait(4)
            start('200 OK', [('Content-Length', '2')])
            return [b'ok']

        self.app.wsgi_app = handle
        request = self.worker.tpool.submit(self.client.get, '/slow',
                                          environ_overrides={'gunicorn.socket': http})
        self.worker.tpool.submit(self.client.get, '/socket.io/', headers={'Upgrade': 'websocket'},
                                 environ_overrides={'gunicorn.socket': ws})
        self.assertTrue(entered.wait(2))
        self.worker.alive = False
        self.assertTrue(closed.wait(2))
        joining = threading.Event()
        shutdown = self.worker.tpool.shutdown

        def join(**kwargs):
            joining.set()
            shutdown(**kwargs)

        with patch.object(self.worker.tpool, 'shutdown', join):
            with ThreadPoolExecutor(1) as pool:
                finished = pool.submit(self.finish)
                try:
                    self.assertTrue(joining.wait(2))
                    self.assertFalse(self.stopped.is_set())
                finally:
                    release.set()
                finished.result(2)
        self.assertEqual(request.result().data, b'ok')
        self.assertTrue(self.stopped.is_set())
        ws.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        http.shutdown.assert_not_called()


class SubscriberTests(unittest.TestCase):
    def test_control_subscriber_leaves_idle_redis_and_closes_connection(self):
        redis = Mock()
        pubsub = redis.pubsub.return_value
        ready = threading.Event()

        def receive(timeout):
            ready.set()
            cluster_state._sub_stop.wait(timeout)

        pubsub.get_message.side_effect = receive
        with patch.object(cluster_state, '_sub_thread', None), \
             patch.object(cluster_state, '_sub_stop', threading.Event()), \
             patch.object(cluster_state, '_sub_url', None), \
             patch.object(cluster_state, '_state_redis_url', return_value='redis://localhost'), \
             patch.object(cluster_state, 'get_redis', return_value=redis), \
             patch.object(cluster_state, '_new_pubsub_redis', return_value=redis):
            self.assertTrue(cluster_state.start_control_subscriber({}))
            try:
                self.assertTrue(ready.wait(2))
            finally:
                cluster_state.stop_control_subscriber(timeout=1)
            pubsub.close.assert_called_once()
            redis.close.assert_called_once()
