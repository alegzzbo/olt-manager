# gunicorn.conf.py
# Place next to app.py.
# Run: gunicorn -c gunicorn.conf.py 'app:create_app()'


# ── Worker ────────────────────────────────────────────────────────────────────
# gthread: OS threads, compatible with CM's asyncio daemon thread.
# DO NOT use gevent/eventlet — they patch asyncio and break CM.
# Only 1 worker process — CM holds live Telnet sessions (process-level singleton).
worker_class   = 'gthread'
workers        = 1
threads        = 32         # more concurrent HTTP requests — multiple browser tabs
worker_connections = 1000

# ── Binding ───────────────────────────────────────────────────────────────────
bind           = '0.0.0.0:5000'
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

# ── Logging ───────────────────────────────────────────────────────────────────
accesslog      = '-'        # stdout
errorlog       = '-'        # stderr
loglevel       = 'info'
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s %(D)sµs'
