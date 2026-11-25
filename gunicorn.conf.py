"""Gunicorn settings, with worker and connection sizing set by the environment."""
import os

bind = '0.0.0.0:' + os.environ.get('PORT', '8080')
workers = int(os.environ.get('WEB_CONCURRENCY', '2'))
worker_class = 'gthread'
threads = int(os.environ.get('WEB_THREADS', '4'))
timeout = 30
graceful_timeout = 30
keepalive = 5
max_requests = 10000
max_requests_jitter = 1000
preload_app = False
accesslog = None  # Keep account and attempt URLs out of access logs.
errorlog = '-'
control_socket_disable = True
forwarded_allow_ips = os.environ.get('TRUSTED_PROXY_IPS', '')


def worker_exit(server, worker):
    from attendance.v3.postgres import close_pool
    application = getattr(worker, 'wsgi', None)
    if application is not None:
        close_pool(application)
