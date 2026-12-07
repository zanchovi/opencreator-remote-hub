"""gunicorn config for the OpenCreator Remote hub (runs behind Caddy).

Everything tunable comes from env so the image is the same in every place.
"""

import os
import re

from gunicorn import glogging

bind = os.environ.get("GUNICORN_BIND", "0.0.0.0:8000")

# gthread: uploads/downloads block on storage I/O; threads keep /healthz answering meanwhile.
worker_class = "gthread"
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
threads = int(os.environ.get("GUNICORN_THREADS", "4"))

# With gthread this is the worker heartbeat deadline, not a per-request cap.
timeout = int(os.environ.get("GUNICORN_TIMEOUT", "120"))
graceful_timeout = 30
# Must outlive Caddy's idle timeout to backends, or gunicorn closes a kept-alive socket just as
# the proxy reuses it (-> 502).
keepalive = 95

# Recycle workers to bound slow leaks.
max_requests = 1000
max_requests_jitter = 100

# Heartbeat files go to in-memory /dev/shm (no disk-backed stalls, works with a read-only rootfs).
worker_tmp_dir = "/dev/shm"
control_socket_disable = True

# Only trust X-Forwarded-* from the compose network (Caddy). Django's own client-IP logic
# (CLIENT_IP_MODE / TRUSTED_PROXY_CIDRS) is the second layer.
forwarded_allow_ips = os.environ.get("FORWARDED_ALLOW_IPS", "172.16.0.0/12,10.0.0.0/8,127.0.0.1")

# -- logging ---------------------------------------------------------------
# Query strings are never logged (%(U)s is the path only; %(r)s and %(q)s are deliberately not
# used), which covers signed /blob/ URLs (?exp=&sig=) and /accounts/reset/ links. Token-bearing
# URL *paths* are masked too. Mirrors apps/core/logging.py.
_TOKEN_PATHS = re.compile(
    r"^/(blob|accounts/invite|accounts/verify|accounts/setup|w/invite|setup)/[^/]+"
    r"|^/accounts/reset/[^/]+/[^/]+")


class RedactingLogger(glogging.Logger):
    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        path = atoms.get("U") or ""
        atoms["U"] = _TOKEN_PATHS.sub(lambda m: f"/{m.group(1)}/[redacted]" if m.group(1) else "/accounts/reset/[redacted]", path)
        # Defence in depth: blank the atoms that would carry the raw URI if access_log_format changes.
        atoms["r"] = "%s %s %s" % (atoms.get("m"), atoms["U"], atoms.get("H"))
        atoms["q"] = "-"
        atoms["f"] = "-"
        atoms["{referer}i"] = "-"
        for header in ("authorization", "cookie", "proxy-authorization"):
            atoms["{%s}i" % header] = "-"
        return atoms


logger_class = RedactingLogger
accesslog = "-"
errorlog = "-"
loglevel = os.environ.get("GUNICORN_LOG_LEVEL", "info")
access_log_format = (
    '%(h)s %({x-forwarded-for}i)s %(t)s "%(m)s %(U)s %(H)s" %(s)s %(b)s %(M)sms "%(a)s"'
)
