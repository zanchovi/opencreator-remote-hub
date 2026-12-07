"""Shared by the accounts and workspaces tests (imported into each conftest)."""

from types import SimpleNamespace

import pytest
from django.core.cache import cache

from apps.accounts.models import User
from apps.workspaces.services import ensure_personal

PASSWORD = "correct horse battery staple"


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def revoked(monkeypatch):
    """Records revoke_user_mqtt / revoke_device calls (the real ones talk to the broker)."""
    calls = {"users": [], "devices": []}
    monkeypatch.setattr("apps.printers.revocation.revoke_user_mqtt",
                        lambda users, broker=None: calls["users"].append(sorted(u.pk for u in users)))
    monkeypatch.setattr("apps.printers.revocation.revoke_device",
                        lambda device, broker=None, revoke_members=True: (calls["devices"].append(device.pk), device.delete()))
    return calls


@pytest.fixture(autouse=True)
def sent(monkeypatch):
    """Records send_templated calls as (to, template, context)."""
    out = []

    def fake(to, template, context, *, on_commit=True):
        out.append((list(to), template, context))
        return True

    monkeypatch.setattr("apps.core.email.send_templated", fake)
    return out


@pytest.fixture
def make_user(db):
    def make(email="alice@example.com", password=PASSWORD, personal=True, **extra):
        user = User.objects.create_user(email, password, **extra)
        if personal:
            ensure_personal(user)
        return user

    return make


@pytest.fixture
def alice(make_user):
    return make_user("alice@example.com", display_name="Alice")


@pytest.fixture
def bob(make_user):
    return make_user("bob@example.com", display_name="Bob")


@pytest.fixture
def carol(make_user):
    return make_user("carol@example.com")


@pytest.fixture
def mallory(make_user):
    return make_user("mallory@example.com")


@pytest.fixture
def audits(monkeypatch):
    """Records audit(event, **fields) calls from our modules (stored rows only appear on commit)."""
    out = []

    def fake(event, **fields):
        out.append((event, fields))

    for mod in ("apps.accounts.views", "apps.accounts.auth", "apps.accounts.services", "apps.workspaces.services"):
        monkeypatch.setattr(f"{mod}.audit", fake)
    return out


@pytest.fixture
def clock(monkeypatch):
    """Freezes the rate-limit clock at the start of a UTC day, so no hour or day window rolls over mid-test.
    clock.advance(seconds) moves it on."""
    state = SimpleNamespace(now=86400 * 20800 + 1.0)
    state.advance = lambda seconds: setattr(state, "now", state.now + seconds)
    monkeypatch.setattr("apps.core.ratelimit.time", SimpleNamespace(time=lambda: state.now))
    return state
