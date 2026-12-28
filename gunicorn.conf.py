# gunicorn.conf.py
# Place next to app.py.
# Run: gunicorn -c gunicorn.conf.py 'app:create_app()'


# ── Worker ────────────────────────────────────────────────────────────────────
# gthread: OS threads, compatible with CM's asyncio daemon thread.
# DO NOT use gevent/eventlet — they patch asyncio and break CM.
# Default is 1 worker (required for Podman / SQLite / OLT_CONNECTION_OWNER=flask).
# Set GUNICORN_WORKERS>1 only with OLT_CONNECTION_OWNER=service, MariaDB, and Redis.
import os as _os
worker_class   = 'gthread'
try:
    workers    = max(1, int((_os.environ.get('GUNICORN_WORKERS', '1') or '1').strip()))
except ValueError:
    workers    = 1
threads        = 32         # more concurrent HTTP requests — multiple browser tabs

# ── Binding ───────────────────────────────────────────────────────────────────
# When behind a trusted reverse proxy (OLT_TRUSTED_PROXIES>0), default to loopback
# so port 5000 cannot be reached directly to spoof X-Forwarded-For. Override via GUNICORN_BIND.
try:
    _trusted_proxies = max(0, int((_os.environ.get('OLT_TRUSTED_PROXIES', '0') or '0').strip()))
except ValueError:
    _trusted_proxies = 0
bind           = (_os.environ.get('GUNICORN_BIND', '').strip()
                  or ('127.0.0.1:5000' if _trusted_proxies > 0 else '0.0.0.0:5000'))
backlog        = 64

# ── Timeouts ─────────────────────────────────────────────────────────────────
# OLT Telnet commands can take up to 120s (bulk state, OLT signals).
# copy_onu (bulk transfer) can take several minutes.
timeout        = 600

# Лимиты заголовков HTTP (размер тела задаётся в app.py: 2 МБ, импорт Telegram — 256 МБ после входа)
limit_request_line       = 8190     # максимум gunicorn; 0 = без лимита (DoS)
limit_request_fields     = 200
limit_request_field_size = 8190     # размер одного заголовка; 0 = без лимита (DoS)
keepalive      = 5
graceful_timeout = 30


def post_worker_init(worker):
    # Install only in the worker, after Flask-SocketIO has initialized.
    from web_shutdown import WebShutdown
    worker.olt_shutdown = WebShutdown(worker)
    worker.olt_shutdown.start()


def worker_exit(server, worker):
    shutdown = getattr(worker, 'olt_shutdown', None)
    if shutdown is not None:
        shutdown.finish()

# ── Logging ───────────────────────────────────────────────────────────────────
accesslog      = '-'        # stdout
errorlog       = '-'        # stderr
loglevel       = 'info'
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s %(D)sµs'
