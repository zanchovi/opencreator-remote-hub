"""Fixtures shared by the files and jobs tests (imported by both conftest.py files)."""
import hashlib
import uuid

import pytest
from django.test import Client

from apps.accounts.models import User
from apps.files import storage as storage_mod
from apps.files.models import File
from apps.files.storage import get_storage, storage_key
from apps.printers.models import Device
from apps.workspaces.models import Membership, Role, Workspace
from apps.workspaces.middleware import SESSION_KEY

BODY = b"G28\nG1 X10 Y10\n"
SHA = hashlib.sha256(BODY).hexdigest()
SITE = "https://hub.test"


@pytest.fixture(autouse=True)
def local_storage(settings, tmp_path):
    """Local backend in a fresh DATA_DIR, signed for SITE; no cached storage instance leaks between tests."""
    settings.STORAGE_BACKEND = "local"
    settings.DATA_DIR = tmp_path / "data"
    settings.SITE_URL = SITE
    storage_mod._cache.clear()
    yield
    storage_mod._cache.clear()


@pytest.fixture
def make_workspace(db):
    def make(name="Shop"):
        return Workspace.objects.create(name=name)

    return make


@pytest.fixture
def make_member(db):
    """make_member(workspace, role) -> (user, logged-in Client whose current workspace is `workspace`)."""
    counter = iter(range(10_000))

    def make(workspace, role=Role.OPERATOR, email=None, csrf=False):
        user = User.objects.create_user(email or f"user{next(counter)}@example.com", "correct horse battery")
        if workspace is not None:
            Membership.objects.create(workspace=workspace, user=user, role=role)
        client = Client(enforce_csrf_checks=csrf)
        client.force_login(user)
        if workspace is not None:
            session = client.session
            session[SESSION_KEY] = workspace.id
            session.save()
        return user, client

    return make


@pytest.fixture
def make_device(db):
    def make(workspace, name="Printer"):
        return Device.objects.create(workspace=workspace, name=name, secret_hash="0" * 64)

    return make


@pytest.fixture
def make_file(db):
    """A File row (complete by default) whose object exists in storage."""

    def make(workspace, filename="benchy.gcode", body=BODY, status=File.Status.COMPLETE, user=None, upload=True):
        f = File(workspace=workspace, uploaded_by=user, filename=filename, size=len(body),
                 sha256=hashlib.sha256(body).hexdigest(), status=status)
        f.storage_key = storage_key(workspace.id, f.id, filename)
        f.save()
        if upload:
            path = get_storage().path_for(f.storage_key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        return f

    return make


@pytest.fixture
def published(monkeypatch):
    """Records publish_cmd calls instead of talking to the broker."""
    calls = []

    def fake(device_id, type_, data):
        cmd_id = uuid.uuid4().hex
        calls.append({"device_id": device_id, "type": type_, "data": data, "id": cmd_id})
        return cmd_id

    monkeypatch.setattr("apps.printers.publish.publish_cmd", fake)
    return calls
