"""/api/v1/files and /api/v1/files/<id>/complete (PROTOCOL.md 6.1), plus the local /blob PUT they hand out."""
import json
import time
from datetime import timedelta
from urllib.parse import urlsplit

import pytest
from django.utils import timezone

from apps.files.models import File
from apps.files.names import sanitize_filename
from apps.files.storage import get_storage
from apps.files.tests.fixtures import BODY, SHA
from apps.workspaces.models import Role

pytestmark = pytest.mark.django_db


def rel(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}"


def create(client, workspace_id, filename="benchy.gcode", size=len(BODY), sha256=SHA, **extra):
    body = {"workspace_id": workspace_id, "filename": filename, "size": size, "sha256": sha256, **extra}
    return client.post("/api/v1/files", data=json.dumps(body), content_type="application/json")


def put(client, url, body=BODY, **extra):
    return client.put(rel(url), data=body, content_type="application/octet-stream", **extra)


def complete(client, file_id):
    return client.post(f"/api/v1/files/{file_id}/complete")


@pytest.fixture
def ws(make_workspace):
    return make_workspace()


@pytest.fixture
def op(ws, make_member):
    return make_member(ws, Role.OPERATOR)


def test_create_upload_complete(ws, op, settings):
    user, c = op
    r = create(c, ws.id, filename="C:\\models\\My Benchy.gcode")
    assert r.status_code == 201, r.content
    data = r.json()
    assert set(data) == {"file_id", "upload"}
    up = data["upload"]
    assert up["method"] == "PUT" and up["headers"] == {}
    assert up["url"].startswith(f"https://hub.test/blob/w/{ws.id}/{data['file_id']}/My%20Benchy.gcode?")
    assert time.time() < up["expires_at"] <= int(time.time()) + settings.UPLOAD_URL_TTL_S
    assert r["Cache-Control"] == "no-store"

    f = File.objects.get(pk=data["file_id"])
    assert (f.workspace_id, f.uploaded_by_id, f.filename, f.status) == (ws.id, user.id, "My Benchy.gcode", "pending")
    assert f.storage_key == f"w/{ws.id}/{f.id}/My Benchy.gcode"

    r = complete(c, f.id)
    assert r.status_code == 400 and r.json()["error"]["code"] == "not_uploaded"

    assert put(c, up["url"]).status_code == 200
    r = complete(c, f.id)
    assert r.status_code == 200
    fj = r.json()["file"]
    assert set(fj) == {"file_id", "filename", "size", "sha256", "status", "created_at"}
    assert fj["status"] == "complete" and fj["size"] == len(BODY) and fj["sha256"] == SHA
    again = complete(c, f.id)
    assert again.status_code == 200 and again.json()["file"] == fj       # idempotent

    # The upload URL is single-purpose: no PUT once complete.
    assert put(c, up["url"]).status_code == 404
    assert get_storage().path_for(f.storage_key).read_bytes() == BODY


def test_size_mismatch_deletes(ws, op):
    _, c = op
    data = create(c, ws.id, size=len(BODY) + 5).json()
    assert put(c, data["upload"]["url"]).status_code == 200
    r = complete(c, data["file_id"])
    assert r.status_code == 400 and r.json()["error"]["code"] == "size_mismatch"
    assert not File.objects.filter(pk=data["file_id"]).exists()
    assert not list(get_storage().blobs_dir.rglob("*.gcode"))


def test_complete_refused_near_purge_age(ws, op):
    _, c = op
    data = create(c, ws.id).json()
    assert put(c, data["upload"]["url"]).status_code == 200
    File.objects.filter(pk=data["file_id"]).update(created_at=timezone.now() - timedelta(hours=23, minutes=1))
    r = complete(c, data["file_id"])
    assert r.status_code == 400 and r.json()["error"]["code"] == "expired"
    assert File.objects.get(pk=data["file_id"]).status == "pending"


@pytest.mark.parametrize("size", [0, -1, 512 * 1024 * 1024 + 1])
def test_size_limits(ws, op, size):
    r = create(op[1], ws.id, size=size)
    assert r.status_code == 400 and r.json()["error"]["code"] == "too_large"
    assert not File.objects.exists()


def test_max_size_ok(ws, op):
    assert create(op[1], ws.id, size=512 * 1024 * 1024).status_code == 201


def test_max_file_mb_setting(ws, op, settings):
    settings.MAX_FILE_MB = 1
    assert create(op[1], ws.id, size=1024 * 1024 + 1).json()["error"]["code"] == "too_large"


@pytest.mark.parametrize("name", ["x.sh", ".hidden.gcode", " x.gcode", "a;b.gcode", "caf\u00e9.gcode", "x.gcode\n",
                                  "a" * 115 + ".gcode", "a/", "..", "", 5, None, "x" * 1025])
def test_bad_filename(ws, op, name):
    r = create(op[1], ws.id, filename=name)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_filename"


@pytest.mark.parametrize("sha", ["A" * 64, "a" * 63, "g" * 64, "", None])
def test_bad_sha(ws, op, sha):
    r = create(op[1], ws.id, sha256=sha)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"


@pytest.mark.parametrize("size", ["12", 1.5, True, None])
def test_bad_size_type(ws, op, size):
    assert create(op[1], ws.id, size=size).status_code == 400


def test_bad_bodies(ws, op):
    _, c = op
    assert create(c, ws.id, extra_field=1).status_code == 400
    for raw in (b"not json", b"[]", b"null", b'{"filename": "a.gcode"}'):
        r = c.post("/api/v1/files", data=raw, content_type="application/json")
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
    assert c.get("/api/v1/files").status_code == 405


def test_sanitize_matches_agent_table():
    ok = {"a.gcode": "a.gcode", "A B-c_1.GCODE": "A B-c_1.GCODE", "x.3MF": "x.3MF", "x.g": "x.g",
          "x.gco": "x.gco", "../x.gcode": "x.gcode", "a/b.gcode": "b.gcode", "C:\\dir\\y.gcode": "y.gcode",
          "x.gcode  ": "x.gcode", "a" * 114 + ".gcode": "a" * 114 + ".gcode"}
    for k, v in ok.items():
        assert sanitize_filename(k) == v


def test_rate_limit(ws, op, settings):
    _, c = op
    settings.MAX_PENDING_UPLOADS = 1000
    for _ in range(30):
        assert create(c, ws.id).status_code == 201
    r = create(c, ws.id)
    assert r.status_code == 429 and r["Retry-After"] == "60"
    assert r.json()["error"]["code"] == "rate_limited"
    assert File.objects.count() == 30


def test_anonymous(ws, client):
    r = create(client, ws.id)
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthorized"


def test_csrf_enforced(ws, make_member):
    _, c = make_member(ws, Role.OPERATOR, csrf=True)
    assert create(c, ws.id).status_code == 403
    c.get("/files/")                                  # sets the CSRF cookie
    from django.conf import settings
    token = c.cookies[settings.CSRF_COOKIE_NAME].value
    r = c.post("/api/v1/files", data=json.dumps({"workspace_id": ws.id, "filename": "a.gcode", "size": 1,
                                                 "sha256": SHA}),
               content_type="application/json", headers={"X-CSRFToken": token})
    assert r.status_code == 201


# --- tenancy ---------------------------------------------------------------------------------------


def test_non_member_404(ws, op, make_workspace, make_member):
    other_ws = make_workspace("Other")
    _, outsider = make_member(other_ws, Role.OWNER)
    data = create(op[1], ws.id).json()
    assert put(op[1], data["upload"]["url"]).status_code == 200

    r = create(outsider, ws.id)
    assert r.status_code == 404 and r.json() == {"error": {"code": "not_found", "message": "not found"}}
    assert create(outsider, "nope").status_code == 404
    r = complete(outsider, data["file_id"])
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    assert complete(outsider, "01j0000000000000000000000z").status_code == 404
    assert File.objects.get(pk=data["file_id"]).status == "pending"


def test_viewer_cannot_upload(ws, op, make_member):
    _, viewer = make_member(ws, Role.VIEWER)
    assert create(viewer, ws.id).status_code == 404
    data = create(op[1], ws.id).json()
    put(op[1], data["upload"]["url"])
    assert complete(viewer, data["file_id"]).status_code == 404
    assert complete(op[1], data["file_id"]).status_code == 200


def test_owner_can_upload(ws, make_member):
    _, owner = make_member(ws, Role.OWNER)
    assert create(owner, ws.id).status_code == 201


# -- quotas ------------------------------------------------------------------

def test_quota_exceeded_is_413(ws, op, settings):
    _, c = op
    settings.WORKSPACE_QUOTA_MB = 1
    File.objects.create(workspace=ws, filename="a.gcode", size=1024 * 1024 - 10, sha256=SHA,
                        storage_key="k/a", status="complete")
    r = create(c, ws.id)  # 15 bytes would exceed by 5
    assert r.status_code == 413
    err = r.json()["error"]
    assert err["code"] == "quota" and "out of space" in err["message"] and "of 1.0" in err["message"]
    assert File.objects.filter(workspace=ws).count() == 1


def test_quota_counts_pending_and_allows_exact_fit(ws, op, settings):
    _, c = op
    settings.WORKSPACE_QUOTA_MB = 1
    File.objects.create(workspace=ws, filename="a.gcode", size=1024 * 1024 - len(BODY), sha256=SHA,
                        storage_key="k/a", status="pending")
    assert create(c, ws.id).status_code == 201
    assert create(c, ws.id).status_code == 413


def test_quota_is_per_workspace(ws, op, make_workspace, settings):
    _, c = op
    settings.WORKSPACE_QUOTA_MB = 1
    other = make_workspace("Other")
    File.objects.create(workspace=other, filename="a.gcode", size=1024 * 1024, sha256=SHA,
                        storage_key="k/a", status="complete")
    assert create(c, ws.id).status_code == 201


def test_too_many_pending_is_429(ws, op, settings):
    _, c = op
    settings.MAX_PENDING_UPLOADS = 2
    assert create(c, ws.id).status_code == 201
    assert create(c, ws.id).status_code == 201
    r = create(c, ws.id)
    assert r.status_code == 429 and r.json()["error"]["code"] == "too_many_pending"


def test_completed_files_do_not_count_as_pending(ws, op, settings):
    _, c = op
    settings.MAX_PENDING_UPLOADS = 1
    f = File.objects.create(workspace=ws, filename="a.gcode", size=5, sha256=SHA, storage_key="k/a", status="complete")
    assert f.status == "complete"
    assert create(c, ws.id).status_code == 201


def test_daily_byte_budget(ws, op, settings, monkeypatch):
    from apps.files import api_views

    _, c = op
    settings.MAX_PENDING_UPLOADS = 1000
    settings.MAX_FILE_MB = 512
    settings.WORKSPACE_QUOTA_MB = 10**6
    big = 512 * 1024 * 1024
    monkeypatch.setattr(api_views, "FILES_PER_MINUTE", 10_000)
    # 20 GiB / 512 MiB = 40 uploads fit; the 41st is refused.
    assert api_views.DAILY_BUDGET // big == 40
    for _ in range(40):
        assert create(c, ws.id, size=big).status_code == 201
    r = create(c, ws.id, size=big)
    assert r.status_code == 429 and r.json()["error"]["code"] == "daily_limit"


def test_files_page_shows_usage(ws, op, settings):
    _, c = op
    settings.WORKSPACE_QUOTA_MB = 10
    File.objects.create(workspace=ws, filename="a.gcode", size=2 * 1024 * 1024, sha256=SHA,
                        storage_key="k/a", status="complete")
    r = c.get("/files/")
    assert r.status_code == 200
    assert "2.0\xa0MB of 10.0\xa0MB used" in r.content.decode()
