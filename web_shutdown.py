"""Drain this Gunicorn worker's Socket.IO transports before gthread exits."""
import socket
import threading
import time


class WebShutdown:
    def __init__(self, worker):
        self.worker = worker
        self.app = worker.wsgi
        self.server = self.app.extensions['socketio'].server
        self.stopping = threading.Event()
        self.deadline = 0.0
        self.websockets = set()
        self.lock = threading.Condition()
        self.thread = threading.Thread(target=self._watch, name='web-shutdown', daemon=True)

    def start(self):
        self.worker.wsgi = self._dispatch
        self.thread.start()

    def _dispatch(self, environ, start_response):
        if not environ['PATH_INFO'].startswith('/socket.io/'):
            return self.app(environ, start_response)
        ws = (environ.get('gunicorn.socket')
              if environ.get('HTTP_UPGRADE', '').lower() == 'websocket' else None)
        with self.lock:
            if self.stopping.is_set():
                start_response('503 Service Unavailable', [('Content-Length', '0')])
                return []
            if ws is not None:
                self.websockets.add(ws)
        try:
            return self.app(environ, start_response)
        finally:
            if ws is not None:
                with self.lock:
                    self.websockets.discard(ws)
                    self.lock.notify_all()

    def _watch(self):
        # Gunicorn sets alive=False on TERM (also during HUP replacement).
        # Its worker_exit hook alone is too late: gthread waits for WS first.
        while self.worker.alive and not self.stopping.wait(0.1):
            pass
        self.deadline = time.monotonic() + self.worker.cfg.graceful_timeout
        self.stopping.set()
        log = self.worker.log
        clients = self.server.eio.sockets.copy()
        log.info('Web shutdown: closing %d local Engine.IO transports', len(clients))
        for client in clients.values():
            try:
                # Engine.IO CLOSE allows browser reconnection. disconnect()
                # would wait indefinitely for an idle polling client to read.
                client.close(wait=False)
            except Exception:
                log.exception('Web shutdown: Engine.IO close failed')

        # A silent peer or incomplete upgrade may never acknowledge CLOSE.
        # Interrupt only WebSockets still inside their WSGI handler.
        with self.lock:
            self.lock.wait_for(lambda: not self.websockets, timeout=0.5)
            if self.websockets:
                log.info('Web shutdown: waking %d WebSocket readers', len(self.websockets))
            for ws in self.websockets:
                try:
                    ws.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # The peer already closed.
        try:
            self.server.shutdown()
        except Exception:
            log.exception('Web shutdown: Socket.IO background shutdown failed')

    def finish(self):
        self.stopping.set()
        self.thread.join(timeout=2)
        if self.thread.is_alive():
            self.worker.log.warning('Web shutdown: transport cleanup still pending')
        # gthread calls shutdown(wait=False). A request may still be using
        # the local manager. The master enforces the overall graceful timeout.
        self.worker.tpool.shutdown(wait=True)
        self.worker.log.info('Web shutdown: stopping local background tasks')
        stop = self.app.extensions.get('olt_stop_background')
        if stop:
            stop(max(0, self.deadline - time.monotonic()))
        self.worker.log.info('Web shutdown: worker cleanup finished')
