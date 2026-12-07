"""send_file: job.download payload (PROTOCOL.md 5.2), tenancy, rate limit, broker failure."""
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from django.http import Http404
from django.test import Client

from apps.core.models import AuditEvent
from apps.files.models import File
from apps.files.tests.fixtures import BODY, SHA
from apps.jobs.models import Job
from apps.jobs.services import SendError, describe, send_file, status_label
from apps.printers.publish import BrokerUnavailable, DeviceOffline
from apps.workspaces.models import Membership, Role

pytestmark = pytest.mark.django_db(transaction=False)


@pytest.fixture
def ws(make_workspace):
    return make_workspace("Shop")


@pytest.fixture
def setup(ws, make_member, make_file, make_device):
    user, _ = make_member(ws, Role.OPERATOR)
    return user, make_device(ws), make_file(ws)


def test_publishes_one_job_download(setup, published, settings, django_capture_on_commit_callbacks):
    user, device, f = setup
    before = int(time.time())
    with django_capture_on_commit_callbacks(execute=True):
        job = send_file(user, device, f, "queue")
    assert len(published) == 1
    msg = published[0]
    assert msg["device_id"] == device.id and msg["type"] == "job.download"
    data = msg["data"]
    assert set(data) == {"url", "expires_at", "filename", "size", "sha256", "action"}
    assert data["filename"] == "benchy.gcode" and data["size"] == len(BODY) and data["sha256"] == SHA
    assert data["action"] == "queue"
    assert before < data["expires_at"] <= int(time.time()) + settings.JOB_URL_TTL_S
    url = urlsplit(data["url"])
    assert url.scheme == "https" and url.netloc == "hub.test"
    assert url.path == "/blob/" + f.storage_key.replace(" ", "%20")
    assert int(parse_qs(url.query)["exp"][0]) == data["expires_at"]
    # The URL fetches exactly that object.
    got = Client().get(f"{url.path}?{url.query}")
    assert got.status_code == 200 and b"".join(got.streaming_content) == BODY

    job.refresh_from_db()
    assert job.cmd_id == msg["id"] and job.status == "sent" and job.detail == ""
    assert (job.workspace_id, job.device_id, job.file_id, job.created_by_id) == (
        device.workspace_id, device.id, f.id, user.id)
    assert job.filename == "benchy.gcode" and job.action == "queue"
    assert AuditEvent.objects.filter(event="jobs.send").count() == 1


def test_job_ttl_setting(setup, published, settings):
    settings.JOB_URL_TTL_S = 120
    user, device, f = setup
    send_file(user, device, f, "store")
    assert published[0]["data"]["expires_at"] <= int(time.time()) + 120
    assert parse_qs(urlsplit(published[0]["data"]["url"]).query)["exp"][0] == str(published[0]["data"]["expires_at"])


def test_device_and_file_in_different_workspaces(ws, make_workspace, make_member, make_device, make_file, published):
    """Operator in both A and B: a device in A plus a file in B is a 404."""
    other = make_workspace("Other")
    user, _ = make_member(ws, Role.OPERATOR)
    Membership.objects.create(workspace=other, user=user, role=Role.OPERATOR)
    with pytest.raises(Http404):
        send_file(user, make_device(ws), make_file(other), "store")
    with pytest.raises(Http404):
        send_file(user, make_device(other), make_file(ws, filename="b.gcode"), "store")
    assert published == [] and not Job.objects.exists()


def test_viewer_or_outsider(ws, make_workspace, make_member, make_device, make_file, published):
    device, f = make_device(ws), make_file(ws)
    viewer, _ = make_member(ws, Role.VIEWER)
    outsider, _ = make_member(make_workspace("Other"), Role.OWNER)
    for u in (viewer, outsider):
        with pytest.raises(Http404):
            send_file(u, device, f, "print")
    # Operator on the device's workspace only (file elsewhere, where they're a viewer): still 404.
    other = make_workspace("Third")
    op, _ = make_member(ws, Role.OPERATOR)
    Membership.objects.create(workspace=other, user=op, role=Role.VIEWER)
    with pytest.raises(Http404):
        send_file(op, device, make_file(other), "store")
    assert published == []


def test_file_must_be_complete(ws, make_member, make_device, make_file, published):
    user, _ = make_member(ws, Role.OPERATOR)
    f = make_file(ws, status=File.Status.PENDING)
    with pytest.raises(SendError, match="finished uploading"):
        send_file(user, make_device(ws), f, "store")
    assert published == []


def test_stale_file_object_rechecked(setup, published):
    """Status comes from the DB, not the caller's object."""
    user, device, f = setup
    File.objects.filter(pk=f.pk).update(status=File.Status.PENDING)
    with pytest.raises(SendError):
        send_file(user, device, f, "store")
    File.objects.filter(pk=f.pk).delete()
    with pytest.raises(Http404):
        send_file(user, device, f, "store")
    assert published == []


def test_bad_action(setup, published):
    user, device, f = setup
    with pytest.raises(SendError):
        send_file(user, device, f, "delete")
    assert published == []


def test_rate_limit(setup, published):
    user, device, f = setup
    for _ in range(30):
        send_file(user, device, f, "store")
    with pytest.raises(SendError) as e:
        send_file(user, device, f, "store")
    assert e.value.status == 429
    assert len(published) == 30 and Job.objects.count() == 30


def test_job_written_before_publish_with_its_cmd_id(setup, monkeypatch):
    """The printer's reply must find the Job: it exists (status sent) when publish_cmd runs, and the envelope id is
    the Job's cmd_id."""
    seen = []

    def check(device_id, type_, data, msg_id=None):
        seen.append((msg_id, list(Job.objects.values_list("cmd_id", "status"))))
        return msg_id

    monkeypatch.setattr("apps.printers.publish.publish_cmd", check)
    user, device, f = setup
    job = send_file(user, device, f, "store")
    assert seen == [(job.cmd_id, [(job.cmd_id, "sent")])]
    assert len(job.cmd_id) == 32 and int(job.cmd_id, 16) >= 0


def test_broker_unavailable(setup, monkeypatch):
    def down(*a, **kw):
        raise BrokerUnavailable("connection refused")

    monkeypatch.setattr("apps.printers.publish.publish_cmd", down)
    user, device, f = setup
    with pytest.raises(SendError) as e:
        send_file(user, device, f, "print")
    assert str(e.value) == "Couldn't reach the printer service, try again." and e.value.status == 503
    (job,) = Job.objects.all()
    assert job.status == "failed" and job.detail.startswith("unavailable: ")
    assert describe(job) == "Couldn't reach the printer service. Try again."


def test_device_offline(setup, monkeypatch, django_capture_on_commit_callbacks):
    def offline(*a, **kw):
        raise DeviceOffline("no matching subscribers")

    monkeypatch.setattr("apps.printers.publish.publish_cmd", offline)
    user, device, f = setup
    with django_capture_on_commit_callbacks(execute=True), pytest.raises(SendError) as e:
        send_file(user, device, f, "print")
    assert str(e.value) == "Your printer is offline. Turn it on (or check its network) and try again."
    (job,) = Job.objects.all()
    assert job.status == "failed" and job.detail == "offline: The printer is offline."
    assert status_label(job) == "Failed"
    assert describe(job) == "The printer is offline. Turn it on (or check its network) and try again."
    assert AuditEvent.objects.filter(event="jobs.send_failed").count() == 1
    assert not AuditEvent.objects.filter(event="jobs.send").exists()


def test_failure_does_not_overwrite_a_reply(setup, monkeypatch):
    """If the printer's reply already moved the job on (a PUBACK lost after delivery), the failure is not written."""
    def delivered_then_lost(device_id, type_, data, msg_id=None):
        Job.objects.filter(cmd_id=msg_id).update(status="accepted")
        raise BrokerUnavailable("publish not acknowledged")

    monkeypatch.setattr("apps.printers.publish.publish_cmd", delivered_then_lost)
    user, device, f = setup
    with pytest.raises(SendError):
        send_file(user, device, f, "store")
    assert Job.objects.get().status == "accepted"
