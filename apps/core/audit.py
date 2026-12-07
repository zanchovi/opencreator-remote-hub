"""Structured audit logging. Never pass raw emails, tokens, codes, or URLs.

Every call writes one log line and, once the work it describes is committed,
one apps.core.models.AuditEvent row (the staff audit log page). The row is
best effort: writing it never raises and never touches the caller's
transaction, an event from work that was rolled back is not stored, and
neither is one over the per-minute limits below (the log line always is)."""

import logging
import re
import time

from django.conf import settings
from django.core.cache import cache
from django.db import transaction

_log = logging.getLogger("audit")

EVENT_MAX = 60
KEY_MAX = 60
VALUE_MAX = 300
# How much of a value is searched for an email or a token. Only the first
# VALUE_MAX characters are ever stored, so nothing past this can leak.
SCAN_MAX = 2000
REDACTED = "[redacted]"
# Callers already keep these out; this catches the one that slips.
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_LONG_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,}")
# A public id (file=, printer=, ...) is an identifier, not a secret, and what most events are looked up by.
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
# A keyed hash of an IP or an email (ratelimit.hash_value): its start is enough to tell two apart.
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
HASH_KEEP = 12
# Fields that hold slugs and checksums: long, and never a secret.
_PLAIN_KEYS = frozenset({"slug", "sha256"})
_PLAIN_KEY_SUFFIX = "_slugs"

# Events anyone can cause as often as they like without signing in (a refused
# or throttled request): at most NOISY_PER_MINUTE rows of each are stored per
# minute. Every other event counts only toward STORED_PER_MINUTE, the ceiling
# for all rows together. The log line is written regardless.
NOISY_PER_MINUTE = 20
STORED_PER_MINUTE = 2000
NOISY_SUFFIXES = ("rate_limited", "_cooldown", "_global_limit")
NOISY = frozenset({"lockout", "login_fail", "otp_fail"})
_COUNTER_SECONDS = 120  # a counter is read only during its own minute
# A database that is down fails every write: say so once, then again only after a write has worked.
_failing = False


def _clean(v) -> str:
    s = str(v).replace("\r", " ").replace("\n", " ")
    return f'"{s}"' if " " in s else s


def _plain_key(key) -> bool:
    return key is not None and (str(key) in _PLAIN_KEYS or str(key).endswith(_PLAIN_KEY_SUFFIX))


def scrub(value, key=None) -> str:
    """The stored form of one field value: text, at most VALUE_MAX characters.

    - exactly one UUID in its hyphenated form: kept;
    - anything that looks like an email address: "[redacted]";
    - exactly 64 hex characters (a keyed hash): its first HASH_KEEP characters
      and "…", so rows about the same address or IP can still be matched up;
    - any other long token (32 or more URL-safe characters in a row):
      "[redacted]", unless `key` names a field of slugs or checksums
      (slug, *_slugs, sha256).

    Only the first SCAN_MAX characters are examined."""
    s = str(value)
    if _UUID.fullmatch(s):
        return s
    scanned = s[:SCAN_MAX]
    if _EMAIL.search(scanned):
        return REDACTED
    if _plain_key(key):
        return s[:VALUE_MAX]
    if _HEX64.fullmatch(s):
        return s[:HASH_KEEP] + "…"
    if _LONG_TOKEN.search(scanned):
        return REDACTED
    return s[:VALUE_MAX]


def is_noisy(event: str) -> bool:
    return event in NOISY or event.endswith(NOISY_SUFFIXES)


def _bump(key: str) -> int:
    try:
        return cache.incr(key)
    except ValueError:  # the first one this minute
        if cache.add(key, 1, _COUNTER_SECONDS):
            return 1
        return cache.incr(key)  # another worker got there first


def _admit(event: str) -> bool:
    """Count this event against the current minute; False when it is over
    NOISY_PER_MINUTE (a noisy event) or STORED_PER_MINUTE (any). A dropped
    noisy event does not use up the shared ceiling. If the counters can't be
    reached a noisy event is dropped and any other is stored."""
    noisy = is_noisy(event)
    minute = int(time.time() // 60)
    try:
        if noisy:
            count = _bump(f"audit:n:{minute}:{re.sub(r'[^A-Za-z0-9_.-]', '_', event)}")
            if count > NOISY_PER_MINUTE:
                if count == NOISY_PER_MINUTE + 1:  # said once a minute, not once a row
                    _log.warning("event=audit_store_capped name=%s per_minute=%s", _clean(event), NOISY_PER_MINUTE)
                return False
        total = _bump(f"audit:all:{minute}")
        if total > STORED_PER_MINUTE:
            if total == STORED_PER_MINUTE + 1:
                _log.warning("event=audit_store_capped name=* per_minute=%s", STORED_PER_MINUTE)
            return False
        return True
    except Exception as exc:  # noqa: BLE001 - the counters are a guard, not a reason to raise
        _log.debug("event=audit_counter_failed error=%s", type(exc).__name__)
        return not noisy


def _store(event: str, fields: dict) -> None:
    global _failing
    try:
        from .models import AuditEvent

        if not _admit(event):
            return
        # A savepoint when a transaction is open (tests, a commit hook run
        # inside one): a failed INSERT must not leave it unusable.
        with transaction.atomic():
            AuditEvent.objects.create(event=event, fields=fields, role=str(getattr(settings, "ROLE", ""))[:6])
        _failing = False
    except Exception as exc:  # noqa: BLE001 - an audit row is never worth failing the request for
        if not _failing:
            _failing = True
            # The type only: the message could quote the row's values.
            _log.warning("event=audit_store_failed error=%s", type(exc).__name__)


def _persist(event, fields: dict) -> None:
    global _failing
    try:
        row = {str(k)[:KEY_MAX]: scrub(v, k) for k, v in fields.items()}
        name = str(event)[:EVENT_MAX]
        connection = transaction.get_connection()
        if connection.in_atomic_block:
            # Stored only if the surrounding work commits; queued without a query,
            # so this is safe even when the transaction is already broken.
            transaction.on_commit(lambda: _store(name, row))
        else:
            _store(name, row)
    except Exception as exc:  # noqa: BLE001
        if not _failing:
            _failing = True
            _log.warning("event=audit_store_failed error=%s", type(exc).__name__)


def audit(event: str, **fields) -> None:
    parts = [f"event={_clean(event)}"] + [f"{k}={_clean(v)}" for k, v in sorted(fields.items())]
    _log.info(" ".join(parts))
    _persist(event, fields)
