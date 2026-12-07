"""Login lockout page (django-axes AXES_LOCKOUT_CALLABLE)."""

import logging

from django.shortcuts import render

from apps.core.audit import audit
from apps.core import ratelimit
from apps.core.notify import notify_staff
from apps.core.ratelimit import client_ip, hash_value

log = logging.getLogger(__name__)
NOTIFY_WINDOW_S = 3600


def ip_fingerprint(request) -> str:
    """Keyed-hash prefix of the client IP; the raw IP never reaches logs or audit rows."""
    return hash_value(client_ip(request))[:12]


def _notify_lockout(request, candidates) -> None:
    """Email staff once per (username, IP) per hour. Only keyed hashes are used for the key and the body names
    just the IP fingerprint, never the attempted username or the IP."""
    try:
        creds = next((c for c in candidates if isinstance(c, dict)), {})  # position differs between axes versions
        username = str(creds.get("username", ""))
        key = f"lockout_mail:{hash_value(username.strip().lower())}:{hash_value(client_ip(request))}"
        if ratelimit.hit(key, 1, NOTIFY_WINDOW_S):
            notify_staff("Login lockout", f"An account was locked after repeated failed sign-ins (client {ip_fingerprint(request)}).")
    except Exception:  # noqa: BLE001 - the lockout page must render regardless
        log.exception("lockout notification failed")


def lockout_response(request, credentials, *args, **kwargs):
    """axes 9 calls this as (request, original_response, credentials); older versions as (request, credentials).
    Neither is used: nothing from the attempted credentials may reach the page or the log."""
    audit("lockout", ip=ip_fingerprint(request))
    _notify_lockout(request, [credentials, *args])
    response = render(request, "accounts/locked.html", status=429)
    response["Cache-Control"] = "no-store"
    return response
