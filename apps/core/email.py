"""Outbound email (pattern from a sibling Django project: EmailMultiAlternatives with paired .txt/.html templates).
Owned by the core ticket."""

import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string

from apps.core.ratelimit import hash_value

log = logging.getLogger(__name__)


def _send(to: list[str], template: str, context: dict) -> bool:
    try:
        ctx = {**context, "site_name": settings.SITE_NAME, "site_url": settings.SITE_URL}
        subject = " ".join(render_to_string(f"{template}.subject.txt", ctx).split())
        msg = EmailMultiAlternatives(subject, render_to_string(f"{template}.txt", ctx), settings.DEFAULT_FROM_EMAIL, to)
        msg.attach_alternative(render_to_string(f"{template}.html", ctx), "text/html")
        msg.send(fail_silently=False)
    except Exception as exc:  # noqa: BLE001 - email must never break the caller
        # Type and recipient hashes only: the message could quote an address.
        log.warning(
            "event=email_failed template=%s error=%s to=%s",
            template, type(exc).__name__, ",".join(hash_value(a)[:12] for a in to),
        )
        return False
    return True


def send_templated(to: list[str], template: str, context: dict, *, on_commit: bool = True) -> bool:
    """Render templates/<template>.subject.txt, <template>.txt and <template>.html with context (+ site_name,
    site_url), send via Django email. With on_commit, sends after the current transaction commits.
    Returns False (and logs) on failure or when email is disabled; never raises.
    With on_commit the send is deferred, so True means "queued" (False only if disabled/nothing to send)."""
    try:
        if not to:
            return False
        if not settings.EMAIL_ENABLED and "locmem" not in settings.EMAIL_BACKEND:
            log.info("event=email_skipped reason=disabled template=%s", template)
            return False
        to = list(to)
        if on_commit:
            transaction.on_commit(lambda: _send(to, template, context))
            return True
        return _send(to, template, context)
    except Exception as exc:  # noqa: BLE001
        log.warning("event=email_failed template=%s error=%s", template, type(exc).__name__)
        return False
