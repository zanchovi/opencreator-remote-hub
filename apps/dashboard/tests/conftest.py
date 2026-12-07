import importlib
from datetime import timedelta

import pytest
from django.conf import settings as dj_settings
from django.utils import timezone

from apps.accounts.models import User
from apps.core.ids import sha256_hex
from apps.printers.models import Device, PairingClaim
from apps.workspaces.models import Membership, Role, Workspace


def _importable(dotted: str) -> bool:
    module, _, attr = dotted.rpartition(".")
    try:
        return hasattr(importlib.import_module(module), attr)
    except ImportError:
        return False


@pytest.fixture(autouse=True)
def _env(settings):
    settings.ROOT_URLCONF = "apps.dashboard.tests.urls"
    settings.MIDDLEWARE = [m for m in dj_settings.MIDDLEWARE if _importable(m)]
    settings.SITE_URL = "https://hub.example.com"


@pytest.fixture
def make_user(db):
    def make(email):
        return User.objects.create_user(email, "a-long-password-1")
    return make


@pytest.fixture
def world(db, make_user):
    """alice owns 'Shop' and 'Lab', operates 'Club', views 'Friends'. bob owns 'Elsewhere'."""
    alice, bob = make_user("alice@example.com"), make_user("bob@example.com")
    ws = {}
    for name, user, role in [("Shop", alice, Role.OWNER), ("Lab", alice, Role.OWNER), ("Club", alice, Role.OPERATOR),
                             ("Friends", alice, Role.VIEWER), ("Elsewhere", bob, Role.OWNER)]:
        ws[name] = Workspace.objects.create(name=name, created_by=user)
        Membership.objects.create(workspace=ws[name], user=user, role=role)
    status = {
        "state": "printing", "message": "", "klippy": "ready",
        "job": {"filename": "remote/benchy.gcode", "progress": 0.42, "print_duration_s": 600, "eta_s": 3720,
                "layer": {"current": 12, "total": 240}},
        "temps": {"extruder": {"actual": 209.6, "target": 210}, "heater_bed": {"actual": 60, "target": 60},
                  "temperature_sensor chamber": {"actual": 31.2}},
        "queue": {"state": "ready", "jobs": [{"job_id": "q1", "filename": "remote/cube.gcode"}]},
    }
    dev = {name: Device.objects.create(workspace=ws[name], name=f"{name} printer", secret_hash="x", online=True,
                                       last_status=status)
           for name in ws}
    return {"alice": alice, "bob": bob, "ws": ws, "dev": dev}


def login(client, user, workspace=None):
    client.force_login(user)
    if workspace is not None:
        s = client.session
        s["workspace_id"] = workspace.id
        s.save()
    return client


@pytest.fixture
def claim(db):
    def make(code="ABCD-EFGH", **kw):
        return PairingClaim.objects.create(
            code_hash=sha256_hex(code.replace("-", "")), secret_hash="s", name=kw.get("name", "creator5pro-7f3a"),
            model="Creator5Pro", agent_version="1.0.0", source_ip="203.0.113.7",
            expires_at=kw.get("expires_at", timezone.now() + timedelta(minutes=10)),
        )
    return make
