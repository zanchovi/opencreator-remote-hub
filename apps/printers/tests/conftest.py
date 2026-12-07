import importlib

import pytest
from django.conf import settings as dj_settings

from apps.accounts.models import User
from apps.workspaces.models import Membership, Role, Workspace


def _importable(dotted: str) -> bool:
    module, _, attr = dotted.rpartition(".")
    try:
        return hasattr(importlib.import_module(module), attr)
    except ImportError:
        return False


@pytest.fixture(autouse=True)
def _middleware(settings):
    """Middleware other tickets are still building (apps.core.middleware, apps.workspaces.middleware) is left out
    until it exists; everything that exists, including CSRF and sessions, stays."""
    settings.MIDDLEWARE = [m for m in dj_settings.MIDDLEWARE if _importable(m)]


class FakeBroker:
    def __init__(self):
        self.calls = []

    def ban(self, as_, who, seconds, reason):
        self.calls.append(("ban", as_, who, seconds))
        return True

    def kick(self, clientid):
        self.calls.append(("kick", clientid))

    def kick_username(self, username):
        self.calls.append(("kick_username", username))


@pytest.fixture
def broker(monkeypatch):
    fake = FakeBroker()
    monkeypatch.setattr("apps.printers.revocation.get_broker_admin", lambda: fake)
    return fake


@pytest.fixture
def make_user(db):
    n = {"i": 0}

    def make(email=None):
        n["i"] += 1
        return User.objects.create_user(email or f"user{n['i']}@example.com", "correct horse battery")
    return make


@pytest.fixture
def make_workspace(db):
    def make(name="Shop", members=()):
        ws = Workspace.objects.create(name=name)
        for user, role in members:
            Membership.objects.create(workspace=ws, user=user, role=role)
        return ws
    return make


def login(client, user):
    client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")


__all__ = ["FakeBroker", "Role", "login"]
