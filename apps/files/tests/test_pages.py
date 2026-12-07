"""Files pages: library, delete, send to printer (tenancy and roles)."""
import uuid

import pytest

from apps.files.models import File
from apps.files.storage import get_storage
from apps.jobs.models import Job
from apps.printers.publish import BrokerUnavailable
from apps.workspaces.models import Role

pytestmark = pytest.mark.django_db


@pytest.fixture
def ws(make_workspace):
    return make_workspace("Shop")


@pytest.fixture
def published(monkeypatch):
    """Records publish_cmd calls; honours the caller's msg_id like the real one (send_file now passes it)."""
    calls = []

    def fake(device_id, type_, data, msg_id=None):
        cmd_id = msg_id or uuid.uuid4().hex
        calls.append({"device_id": device_id, "type": type_, "data": data, "id": cmd_id})
        return cmd_id

    monkeypatch.setattr("apps.printers.publish.publish_cmd", fake)
    return calls


def test_list_as_operator(ws, make_member, make_file):
    user, c = make_member(ws, Role.OPERATOR)
    user.display_name = "Ada"
    user.save()
    make_file(ws, filename="benchy.gcode", user=user)
    r = c.get("/files/")
    assert r.status_code == 200
    html = r.content.decode()
    assert "benchy.gcode" in html and "Ada" in html
    assert "data-upload" in html and 'name="csrf-token"' in html
    assert "Send to printer" in html and "Delete" in html
    assert "js/upload.js" in html


def test_list_as_viewer(ws, make_member, make_file):
    _, c = make_member(ws, Role.VIEWER)
    make_file(ws)
    html = c.get("/files/").content.decode()
    assert "benchy.gcode" in html
    assert "data-upload" not in html and "Send to printer" not in html and "Delete" not in html


def test_empty_state(ws, make_member):
    _, c = make_member(ws, Role.VIEWER)
    html = c.get("/files/").content.decode()
    assert "No files yet. Upload a .gcode or .3mf from your slicer." in html


def test_list_only_current_workspace(ws, make_workspace, make_member, make_file):
    other = make_workspace("Other")
    make_file(other, filename="secret.gcode")
    make_file(ws, filename="mine.gcode")
    _, c = make_member(ws, Role.OWNER)
    html = c.get("/files/").content.decode()
    assert "mine.gcode" in html and "secret.gcode" not in html
    # Pointing the session at a workspace the user isn't in doesn't help.
    s = c.session
    s["workspace_id"] = other.id
    s.save()
    assert "secret.gcode" not in c.get("/files/").content.decode()
    assert "secret.gcode" not in c.get("/files/table").content.decode()


def test_filename_escaped(ws, make_member, make_file):
    f = make_file(ws)
    File.objects.filter(pk=f.pk).update(filename="<b>x</b>.gcode")   # can't pass sanitize; belt and braces
    _, c = make_member(ws, Role.OPERATOR)
    html = c.get("/files/").content.decode()
    assert "<b>x</b>" not in html and "&lt;b&gt;x&lt;/b&gt;.gcode" in html


def test_anonymous_redirected(client):
    r = client.get("/files/")
    assert r.status_code == 302


def test_delete(ws, make_member, make_file):
    _, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws)
    path = get_storage().path_for(f.storage_key)
    assert c.get(f"/files/{f.id}/delete").status_code == 405
    r = c.post(f"/files/{f.id}/delete")
    assert r.status_code == 302 and r["Location"] == "/files/"
    assert not File.objects.filter(pk=f.pk).exists() and not path.exists()


def test_delete_keeps_job_history(ws, make_member, make_file, make_device):
    user, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws)
    job = Job.objects.create(workspace=ws, device=make_device(ws), file=f, created_by=user, filename=f.filename,
                             action="store", cmd_id="a" * 32)
    assert c.post(f"/files/{f.id}/delete").status_code == 302
    job.refresh_from_db()
    assert job.file_id is None and job.filename == "benchy.gcode"


def test_viewer_and_outsider_cannot_delete(ws, make_workspace, make_member, make_file):
    f = make_file(ws)
    _, viewer = make_member(ws, Role.VIEWER)
    _, outsider = make_member(make_workspace("Other"), Role.OWNER)
    assert viewer.post(f"/files/{f.id}/delete").status_code == 404
    assert outsider.post(f"/files/{f.id}/delete").status_code == 404
    assert File.objects.filter(pk=f.pk).exists()
    assert get_storage().path_for(f.storage_key).exists()


# --- send to printer -------------------------------------------------------------------------------


def test_send_form_lists_same_workspace_devices(ws, make_workspace, make_member, make_file, make_device):
    _, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws)
    make_device(ws, "Shop K1")
    make_device(make_workspace("Other"), "Other K1")
    html = c.get(f"/files/{f.id}/send").content.decode()
    assert "Shop K1" in html and "Other K1" not in html
    assert "Store on printer" in html and "Add to printer queue" in html and "Print now" in html


def test_send_no_devices(ws, make_member, make_file):
    _, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws)
    assert "No printers yet" in c.get(f"/files/{f.id}/send").content.decode()


def test_send(ws, make_member, make_file, make_device, published):
    user, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws)
    d = make_device(ws)
    r = c.post(f"/files/{f.id}/send", {"device": d.id, "action": "queue"})
    job = Job.objects.get()
    assert r.status_code == 302 and r["Location"] == f"/jobs/{job.id}/"
    assert (job.device_id, job.file_id, job.action, job.created_by_id) == (d.id, f.id, "queue", user.id)
    assert len(published) == 1


def test_send_invalid_action(ws, make_member, make_file, make_device, published):
    _, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws)
    d = make_device(ws)
    assert c.post(f"/files/{f.id}/send", {"device": d.id, "action": "delete"}).status_code == 400
    assert c.post(f"/files/{f.id}/send", {"action": "store"}).status_code == 400
    assert published == [] and not Job.objects.exists()


def test_send_broker_unavailable(ws, make_member, make_file, make_device, monkeypatch):
    def down(*a, **kw):
        raise BrokerUnavailable("connection refused")

    monkeypatch.setattr("apps.printers.publish.publish_cmd", down)
    _, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws)
    d = make_device(ws)
    r = c.post(f"/files/{f.id}/send", {"device": d.id, "action": "print"})
    assert r.status_code == 503
    assert "reach the printer service, try again" in r.content.decode()
    assert Job.objects.get().status == Job.Status.FAILED  # recorded, so the history shows what happened


def test_send_device_in_other_workspace_404(ws, make_workspace, make_member, make_file, make_device, published):
    """Operator in both workspaces: device in A + file in B is still a 404."""
    other = make_workspace("Other")
    user, c = make_member(ws, Role.OPERATOR)
    from apps.workspaces.models import Membership
    Membership.objects.create(workspace=other, user=user, role=Role.OPERATOR)
    f = make_file(ws)
    d_other = make_device(other)
    assert c.post(f"/files/{f.id}/send", {"device": d_other.id, "action": "store"}).status_code == 404
    assert published == [] and not Job.objects.exists()


def test_send_viewer_and_outsider_404(ws, make_workspace, make_member, make_file, make_device, published):
    f = make_file(ws)
    d = make_device(ws)
    _, viewer = make_member(ws, Role.VIEWER)
    _, outsider = make_member(make_workspace("Other"), Role.OWNER)
    for c in (viewer, outsider):
        assert c.get(f"/files/{f.id}/send").status_code == 404
        assert c.post(f"/files/{f.id}/send", {"device": d.id, "action": "store"}).status_code == 404
    assert published == []


def test_send_pending_file_404(ws, make_member, make_file):
    _, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws, status=File.Status.PENDING)
    assert c.get(f"/files/{f.id}/send").status_code == 404


# --- UX: labels, states, send form ------------------------------------------------------------------------


def test_file_rows_are_labelled_and_deletes_confirm(ws, make_member, make_file):
    _, c = make_member(ws, Role.OPERATOR)
    make_file(ws, filename="cube.gcode")
    html = c.get("/files/").content.decode()
    assert html.count("<td") == html.count("<td data-label=")
    assert "data-confirm=" in html and "btn-danger-outline" in html and 'btn-sm"' not in html


def test_incomplete_upload_row_explains_and_offers_remove(ws, make_member, make_file):
    _, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws, filename="half.gcode", status="pending")
    html = c.get("/files/").content.decode()
    assert "Upload incomplete" in html and "The upload didn't finish." in html
    assert "Remove</button>" in html and f"/files/{f.id}/send" not in html


def test_send_form_shows_printer_states_and_disables_offline(ws, make_member, make_file, make_device):
    _, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws)
    on = make_device(ws, "Online K1")
    on.online = True
    on.save()
    busy = make_device(ws, "Busy K1")
    busy.online, busy.last_status = True, {"state": "printing"}
    busy.save()
    make_device(ws, "Sleeping K1")
    html = c.get(f"/files/{f.id}/send").content.decode()
    assert "Online</span>" in html and "Printing</span>" in html and "(offline)" in html
    assert html.count(" disabled>") == 1
    assert 'value="print" checked' in html
    assert "Starts right away if the printer is free" in html


def test_send_form_preselects_the_only_online_printer(ws, make_member, make_file, make_device):
    _, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws)
    d = make_device(ws, "Only K1")
    d.online = True
    d.save()
    make_device(ws, "Sleeping K1")
    html = c.get(f"/files/{f.id}/send").content.decode()
    assert f'value="{d.id}" checked' in html


def test_send_error_keeps_choices(ws, make_member, make_file, make_device, monkeypatch):
    from apps.printers import publish

    def down(*a, **k):
        raise publish.BrokerUnavailable()

    monkeypatch.setattr(publish, "publish_cmd", down)
    _, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws)
    a, b = make_device(ws, "A"), make_device(ws, "B")
    for d in (a, b):
        d.online = True
        d.save()
    r = c.post(f"/files/{f.id}/send", {"device": b.id, "action": "queue"})
    html = r.content.decode()
    assert r.status_code == 503 and "Couldn&#x27;t reach the printer service" in html
    assert f'value="{b.id}" checked' in html and 'value="queue" checked' in html


def test_send_without_choosing_a_printer_says_so(ws, make_member, make_file, make_device):
    _, c = make_member(ws, Role.OPERATOR)
    f = make_file(ws)
    make_device(ws)
    r = c.post(f"/files/{f.id}/send", {"action": "print"})
    assert r.status_code == 400 and "Choose a printer." in r.content.decode()
