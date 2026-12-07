"""Jobs pages: history, detail, and the live status fragment (HTMX polling until terminal)."""
import pytest

from apps.jobs.models import Job
from apps.jobs.services import status_label
from apps.workspaces.models import Role

pytestmark = pytest.mark.django_db


@pytest.fixture
def ws(make_workspace):
    return make_workspace("Shop")


@pytest.fixture
def make_job(make_device, make_file):
    counter = iter(range(10_000))

    def make(workspace, device=None, status=Job.Status.SENT, detail="", filename="benchy.gcode"):
        device = device or make_device(workspace)
        return Job.objects.create(workspace=workspace, device=device, file=make_file(workspace, filename=filename),
                                  filename=filename, action="print", cmd_id=f"{next(counter):032x}", status=status,
                                  detail=detail)

    return make


LABELS = {
    "sent": "Sent",
    "accepted": "Waiting to start",
    "downloading": "Downloading",
    "stored": "On the printer",
    "queued": "In the printer's queue",
    "printing": "Printing",
}


@pytest.mark.parametrize("status", list(Job.Status.values))
def test_status_fragment_polls_until_terminal(ws, make_member, make_job, status):
    _, c = make_member(ws, Role.VIEWER)
    job = make_job(ws, status=status, detail="checksum: mismatch")
    r = c.get(f"/jobs/{job.id}/status")
    assert r.status_code == 200 and r["Cache-Control"] == "no-store"
    html = r.content.decode()
    if status in Job.TERMINAL:
        assert "hx-get" not in html and "hx-trigger" not in html
    else:
        assert f'hx-get="/jobs/{job.id}/status"' in html
        assert 'hx-trigger="every 3s"' in html and 'hx-swap="outerHTML"' in html
    if status in ("rejected", "failed"):
        assert "Failed" in html and "The file arrived damaged." in html and "mismatch" not in html
    else:
        assert LABELS[status].replace("'", "&#x27;") in html


def test_status_label_failed_without_detail(ws, make_job):
    assert status_label(make_job(ws, status="failed")) == "Failed"


def test_detail_is_escaped(ws, make_member, make_job):
    _, c = make_member(ws, Role.VIEWER)
    job = make_job(ws, status="failed", detail='<script>alert(1)</script>')
    for url in (f"/jobs/{job.id}/status", f"/jobs/{job.id}/", "/jobs/"):
        html = c.get(url).content.decode()
        assert "<script>alert(1)" not in html  # printer text never reaches the page raw; a fixed sentence does
        assert "The printer couldn&#x27;t take the file." in html


def test_detail_page_polls(ws, make_member, make_job):
    _, c = make_member(ws, Role.VIEWER)
    job = make_job(ws, status="downloading")
    html = c.get(f"/jobs/{job.id}/").content.decode()
    assert "benchy.gcode" in html and f'hx-get="/jobs/{job.id}/status"' in html


def test_list_and_device_filter(ws, make_member, make_job, make_device):
    _, c = make_member(ws, Role.VIEWER)
    k1, k2 = make_device(ws, "K1"), make_device(ws, "K2")
    make_job(ws, device=k1, filename="one.gcode")
    make_job(ws, device=k2, filename="two.gcode")
    html = c.get("/jobs/").content.decode()
    assert "one.gcode" in html and "two.gcode" in html
    html = c.get(f"/jobs/?device={k1.id}").content.decode()
    assert "one.gcode" in html and "two.gcode" not in html


def test_list_empty(ws, make_member):
    _, c = make_member(ws, Role.VIEWER)
    assert "No jobs yet" in c.get("/jobs/").content.decode()


def test_list_only_current_workspace(ws, make_workspace, make_member, make_job, make_device):
    other = make_workspace("Other")
    make_job(other, filename="secret.gcode")
    other_device = make_device(other, "Their K1")
    _, c = make_member(ws, Role.OWNER)
    assert "secret.gcode" not in c.get("/jobs/").content.decode()
    assert c.get(f"/jobs/?device={other_device.id}").status_code == 404
    assert c.get("/jobs/?device=nope").status_code == 404


def test_non_member_404(ws, make_workspace, make_member, make_job):
    job = make_job(ws)
    _, outsider = make_member(make_workspace("Other"), Role.OWNER)
    assert outsider.get(f"/jobs/{job.id}/").status_code == 404
    assert outsider.get(f"/jobs/{job.id}/status").status_code == 404
    assert outsider.get("/jobs/nope/status").status_code == 404


def test_anonymous_redirected(ws, make_job, client):
    job = make_job(ws)
    assert client.get(f"/jobs/{job.id}/status").status_code == 302
    assert client.get("/jobs/").status_code == 302


# --- UX: filters, labels -----------------------------------------------------------------------------------


@pytest.mark.parametrize("flt,expected", [
    ("", {"sent", "queued", "stored", "failed", "rejected"}),
    ("active", {"sent"}),
    ("failed", {"failed", "rejected"}),
    ("done", {"stored", "queued"}),
    ("bogus", {"sent", "queued", "stored", "failed", "rejected"}),
])
def test_status_filter(ws, make_member, make_job, flt, expected):
    _, c = make_member(ws, Role.VIEWER)
    for st in ("sent", "queued", "stored", "failed", "rejected"):
        make_job(ws, status=st, filename=f"{st}.gcode")
    html = c.get("/jobs/", {"status": flt}).content.decode()
    shown = {st for st in ("sent", "queued", "stored", "failed", "rejected") if f"{st}.gcode" in html}
    assert shown == expected


def test_list_has_autosubmit_filters_and_labelled_cells(ws, make_member, make_job):
    _, c = make_member(ws, Role.VIEWER)
    make_job(ws)
    html = c.get("/jobs/").content.decode()
    assert "data-autosubmit" in html and "<noscript><button" in html and 'name="status"' in html
    assert "js/autosubmit.js" in html
    assert html.count("<td") == html.count("<td data-label=")


def test_status_and_device_filters_combine_and_empty_result_explains(ws, make_member, make_job):
    _, c = make_member(ws, Role.VIEWER)
    make_job(ws, status="sent")
    html = c.get("/jobs/", {"status": "failed"}).content.decode()
    assert "No matching jobs" in html and "No jobs yet" not in html


def test_rejected_job_shows_as_failed(ws, make_member, make_job):
    _, c = make_member(ws, Role.VIEWER)
    job = make_job(ws, status="rejected", detail="busy: printer is already printing")
    html = c.get(f"/jobs/{job.id}/").content.decode()
    assert "Failed" in html and "Rejected" not in html
