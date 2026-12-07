import pytest
from django.test import Client
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.accounts.models import User

PASSWORD = "correct horse battery 42"


@pytest.fixture
def audits(monkeypatch):
    """Every staff_audit event name + fields, in order."""
    calls = []
    monkeypatch.setattr("apps.staff.auth.audit", lambda event, **f: calls.append((event, f)))
    return calls


@pytest.fixture
def staff_user(db):
    return User.objects.create_user("staff@example.com", PASSWORD, is_staff=True)


@pytest.fixture
def totp(staff_user):
    return TOTPDevice.objects.create(user=staff_user, name="t", confirmed=True)


def verified_client(user, device) -> Client:
    c = Client()
    c.force_login(user)
    s = c.session
    s[DEVICE_ID_SESSION_KEY] = device.persistent_id
    s.save()
    return c


@pytest.fixture
def staff_client(staff_user, totp):
    return verified_client(staff_user, totp)
