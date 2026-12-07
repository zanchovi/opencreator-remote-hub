"""The one way to email staff (alerts, lockouts, security events)."""

import logging

from django.conf import settings
from django.core.mail import send_mail

log = logging.getLogger(__name__)


def notify_staff(subject: str, body: str) -> bool:
    """Email settings.STAFF_EMAIL. Never raises: a mail outage must not break
    the caller; failures are logged (subject only) and return False."""
    if not settings.STAFF_EMAIL:
        return False
    subject = f"[{settings.SITE_NAME}] {subject}".replace("\r", " ").replace("\n", " ")
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [settings.STAFF_EMAIL])
    except Exception:
        log.exception("staff notification failed: %s", subject)
        return False
    return True
