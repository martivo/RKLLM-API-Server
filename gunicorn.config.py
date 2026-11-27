import logging
import os

workers = int(os.environ.get('GUNICORN_WORKERS', 1))
worker_class = 'gthread'
threads = int(os.environ.get('GUNICORN_THREADS', 4))
timeout = int(os.environ.get('GUNICORN_TIMEOUT', 300))
# Intentionally equal to timeout — NPU inference can run for the full timeout duration
graceful_timeout = int(os.environ.get('GUNICORN_TIMEOUT', 300))
bind = os.environ.get('GUNICORN_BIND', '0.0.0.0:8000')
loglevel = os.environ.get('GUNICORN_LOG_LEVEL', 'info')
accesslog = '-'
errorlog = '-'


class _SkipProbes(logging.Filter):
    """Keep the healthcheck and Prometheus scrapes out of the access log."""

    def filter(self, record):
        msg = record.getMessage()
        return '"GET /health ' not in msg and '"GET /metrics ' not in msg


def on_starting(server):
    logging.getLogger('gunicorn.access').addFilter(_SkipProbes())
