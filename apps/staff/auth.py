"""Staff portal access (ROLE=admin only): an active is_staff user who has also passed TOTP / recovery code."""

from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.http import Http404
from django.urls import reverse

from apps.core.audit import audit
from apps.core.ratelimit import client_ip, hash_value

STAFF_SESSION_AGE = 12 * 3600  # seconds; staff sessions are shorter than the end-user two weeks
NO_STORE = "private, no-store"


def ip_fingerprint(request) -> str:
    """Keyed-hash prefix of the client IP; the raw IP is never logged or stored."""
    return hash_value(client_ip(request))[:12]


def staff_audit(request, event: str, **fields) -> None:
    """One audit row for a staff action: who (user id), from where (hashed IP), what."""
    user = getattr(request, "user", None)
    actor = user.pk if user is not None and user.is_authenticated else "-"
    audit(event, actor=actor, ip=ip_fingerprint(request), **fields)


def is_verified_staff(user) -> bool:
    return bool(user and user.is_authenticated and user.is_active and user.is_staff and user.is_verified())


def _gate(request):
    """None when the request is from an OTP-verified staff user; otherwise a redirect, or Http404 for a
    signed-in non-staff user (the portal's existence is not confirmed to them)."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return redirect_to_login(request.get_full_path(), reverse("staff:login"))
    if not (user.is_active and user.is_staff):
        raise Http404
    if not user.is_verified():
        return redirect_to_login(request.get_full_path(), reverse("staff:verify"))
    return None


def _no_store(response):
    if response is not None and hasattr(response, "headers"):
        response["Cache-Control"] = NO_STORE
    return response


def staff_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        denied = _gate(request)
        if denied is not None:
            return _no_store(denied)
        return _no_store(view_func(request, *args, **kwargs))

    return wrapper
