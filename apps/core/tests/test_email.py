import logging

import pytest
from django.core import mail
from django.db import transaction

from apps.core.email import send_templated
from apps.core.notify import notify_staff

pytestmark = pytest.mark.django_db
LOCMEM = "django.core.mail.backends.locmem.EmailBackend"


@pytest.fixture(autouse=True)
def _locmem(settings):
    settings.EMAIL_BACKEND = LOCMEM
    settings.EMAIL_ENABLED = True
    settings.STAFF_EMAIL = "staff@example.com"


def test_sends_multipart_with_site_context():
    assert send_templated(["a@example.com"], "email/test_message", {"name": "Ann"}, on_commit=False) is True
    (m,) = mail.outbox
    assert m.to == ["a@example.com"]
    assert m.subject == "Test message for Ann"
    assert "Hello Ann" in m.body and "OpenCreator Remote" in m.body
    html, ctype = m.alternatives[0]
    assert ctype == "text/html" and "<p>Hello Ann," in html and "http://localhost:8000" in html


def test_html_escaped_but_text_not():
    send_templated(["a@example.com"], "email/test_message", {"name": "<b>&"}, on_commit=False)
    m = mail.outbox[0]
    assert "<b>&" in m.body and "&lt;b&gt;&amp;" in m.alternatives[0][0]


def test_subject_is_one_line():
    send_templated(["a@example.com"], "email/test_message", {"name": "A\nB"}, on_commit=False)
    assert "\n" not in mail.outbox[0].subject


def test_on_commit_defers_until_commit(django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        assert send_templated(["a@example.com"], "email/test_message", {"name": "A"}) is True
        assert mail.outbox == []
    for cb in callbacks:
        cb()
    assert len(mail.outbox) == 1


def test_rolled_back_transaction_sends_nothing(django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        try:
            with transaction.atomic():
                send_templated(["a@example.com"], "email/test_message", {"name": "A"})
                raise RuntimeError
        except RuntimeError:
            pass
    assert mail.outbox == []


def test_disabled_returns_false(settings):
    settings.EMAIL_ENABLED = False
    settings.EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
    assert send_templated(["a@example.com"], "email/test_message", {"name": "A"}, on_commit=False) is False
    assert mail.outbox == []


def test_missing_template_never_raises_and_log_has_no_address(caplog):
    caplog.set_level(logging.WARNING)
    assert send_templated(["secret.person@example.com"], "email/nope", {}, on_commit=False) is False
    assert "secret.person" not in caplog.text and "example.com" not in caplog.text
    assert "email_failed" in caplog.text


def test_backend_failure_never_raises(settings):
    settings.EMAIL_BACKEND = "nonexistent.backend.Backend"
    settings.EMAIL_ENABLED = True
    assert send_templated(["a@example.com"], "email/test_message", {"name": "A"}, on_commit=False) is False


def test_no_recipients_is_false():
    assert send_templated([], "email/test_message", {"name": "A"}, on_commit=False) is False


def test_notify_staff():
    assert notify_staff("Lockout\nx", "body") is True
    m = mail.outbox[0]
    assert m.to == ["staff@example.com"] and m.subject == "[OpenCreator Remote] Lockout x"


def test_notify_staff_unconfigured_or_failing(settings):
    settings.STAFF_EMAIL = ""
    assert notify_staff("s", "b") is False
    settings.STAFF_EMAIL = "staff@example.com"
    settings.EMAIL_BACKEND = "nonexistent.backend.Backend"
    assert notify_staff("s", "b") is False
