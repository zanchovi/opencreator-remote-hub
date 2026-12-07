"""Shared-cache fixed-window rate limiting + IP helpers (R19-R21)."""

import hashlib
import hmac
import secrets
import time

from django.conf import settings
from django.http import HttpRequest


def client_ip(request: HttpRequest) -> str:
    """Resolved client IP (see apps.core.clientip for the trust model)."""
    from apps.core.clientip import resolve

    return resolve(request)


def hash_value(value: str) -> str:
    """Keyed hash for storing/logging IPs and emails without the raw value."""
    return hmac.new(settings.SECRET_KEY.encode(), value.strip().lower().encode(), hashlib.sha256).hexdigest()


def hit(key: str, limit: int, window_seconds: int) -> bool:
    """Count one event for `key` in the current fixed window.
    Returns True if allowed (count <= limit), False if over the limit.

    Atomic across workers/pods: get_or_create on a unique (key, window) row,
    then an UPDATE count = count + 1 and read back inside one transaction.
    """
    from datetime import timedelta

    from django.db import transaction
    from django.db.models import F
    from django.utils import timezone

    from apps.core.models import RateCounter

    now = time.time()
    window = int(now // window_seconds)
    digest = hashlib.sha256(f"{window_seconds}:{key}".encode()).hexdigest()
    expires = timezone.now() + timedelta(seconds=(window + 1) * window_seconds - now + 5)
    with transaction.atomic():
        row, _ = RateCounter.objects.get_or_create(key=digest, window=window, defaults={"expires_at": expires})
        RateCounter.objects.filter(pk=row.pk).update(count=F("count") + 1)
        count = RateCounter.objects.values_list("count", flat=True).get(pk=row.pk)
    if secrets.randbelow(200) == 0:  # opportunistic purge of dead windows
        RateCounter.objects.filter(expires_at__lt=timezone.now()).delete()
    return count <= limit
