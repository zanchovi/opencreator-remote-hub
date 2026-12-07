import json
import uuid

import pytest
from django.core import mail
from django.test import override_settings

from apps.accounts.models import User
from apps.jobs.models import Job
from apps.mqttbridge.handlers import Handler
from apps.printers.models import Device
from apps.workspaces.models import Membership, Role, Workspace

P = "ocr/v1"
pytestmark = pytest.mark.django_db


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def h(clock):
    return Handler(P, clock=clock)


@pytest.fixture
def setup(db):
    user = User.objects.create_user("a@x.com", "pw-long-enough-1")
    ws = Workspace.objects.create(name="w")
    devs = [Device.objects.create(workspace=ws, name=f"p{i}", secret_hash="0" * 64) for i in range(2)]

    def make_job(dev, action="print", status="sent"):
        return Job.objects.create(workspace=ws, device=dev, filename="b.gcode", action=action,
                                  cmd_id=uuid.uuid4().hex, status=status, created_by=user).cmd_id
    return ws, devs[0], devs[1], make_job


def env(type_, data, v=1):
    return json.dumps({"v": v, "id": "x" * 32, "ts": 1, "type": type_, "data": data}).encode()


def topic(dev, leaf):
    return f"{P}/d/{dev.id}/{leaf}"


def job(cmd):
    return Job.objects.get(cmd_id=cmd)


def test_resp_ok_then_progress_then_finished(h, setup):
    _, dev, _, make_job = setup
    cmd = make_job(dev, action="store")
    h.handle(topic(dev, "resp"), env("resp", {"req_id": cmd, "ok": True, "result": {}}), False)
    assert job(cmd).status == "accepted"
    h.handle(topic(dev, "event"), env("download.progress", {"req_id": cmd, "received": 1}), False)
    assert job(cmd).status == "downloading"
    h.handle(topic(dev, "event"), env("download.finished", {"req_id": cmd, "ok": True}), False)
    assert job(cmd).status == "stored" and job(cmd).detail == ""
    h.handle(topic(dev, "event"), env("download.progress", {"req_id": cmd}), False)
    h.handle(topic(dev, "resp"), env("resp", {"req_id": cmd, "ok": False, "error": {"code": "duplicate"}}), False)
    assert job(cmd).status == "stored"


@pytest.mark.parametrize("action,extra,status", [
    ("store", {}, "stored"), ("queue", {}, "queued"), ("print", {}, "printing"),
    ("print", {"queued_instead": True}, "queued"),
])
def test_finished_status_by_action(h, setup, action, extra, status):
    _, dev, _, make_job = setup
    cmd = make_job(dev, action=action, status="downloading")
    h.handle(topic(dev, "event"), env("download.finished", {"req_id": cmd, "ok": True, "error": None, **extra}), False)
    assert job(cmd).status == status


def test_progress_before_resp(h, setup):
    _, dev, _, make_job = setup
    cmd = make_job(dev)
    h.handle(topic(dev, "event"), env("download.progress", {"req_id": cmd}), False)
    h.handle(topic(dev, "resp"), env("resp", {"req_id": cmd, "ok": True}), False)
    assert job(cmd).status == "downloading"


def test_finished_failed_detail_sanitized(h, setup):
    _, dev, _, make_job = setup
    cmd = make_job(dev, status="downloading")
    h.handle(topic(dev, "event"), env("download.finished", {
        "req_id": cmd, "ok": False, "error": {"code": "checksum", "message": "sha256 mismatch\n<b>x</b>"}}), False)
    assert job(cmd).status == "failed" and job(cmd).detail == "checksum: sha256 mismatch <b>x</b>"


def test_resp_rejected_detail_truncated_and_final(h, setup):
    _, dev, _, make_job = setup
    cmd = make_job(dev)
    h.handle(topic(dev, "resp"), env("resp", {"req_id": cmd, "ok": False,
                                              "error": {"code": "busy", "message": "m" * 2000}}), False)
    j = job(cmd)
    assert j.status == "rejected" and j.detail.startswith("busy: mmm") and len(j.detail) == 500
    h.handle(topic(dev, "event"), env("download.finished", {"req_id": cmd, "ok": True}), False)
    assert job(cmd).status == "rejected"


def test_other_device_topic_does_not_move_job(h, setup):
    _, a, b, make_job = setup
    cmd = make_job(a)
    h.handle(topic(b, "resp"), env("resp", {"req_id": cmd, "ok": False, "error": {"code": "busy"}}), False)
    h.handle(topic(b, "event"), env("download.finished", {"req_id": cmd, "ok": True}), False)
    h.handle(topic(b, "event"), env("download.progress", {"req_id": cmd}), False)
    assert job(cmd).status == "sent" and job(cmd).detail == ""


@pytest.mark.parametrize("t", [
    "{P}/d/{dev}/cmd", "{P}/d/{dev}/resp/x", "{P}/d/{DEV}/resp", "other/d/{dev}/resp",
    "{P}/d/{dev}x/resp", "{P}/d/+/resp", "{P}/x/{dev}/resp", "/{P}/d/{dev}/resp",
])
def test_malformed_topic_ignored(h, setup, t):
    _, dev, _, make_job = setup
    cmd = make_job(dev)
    tp = t.format(P=P, dev=dev.id, DEV=dev.id.upper())
    h.handle(tp, env("resp", {"req_id": cmd, "ok": True}), False)
    h.handle(tp, b"{}", False)
    assert job(cmd).status == "sent"
    assert Device.objects.get(id=dev.id).last_seen_at is None


@pytest.mark.parametrize("payload", [
    b"not json", b"\xff\xfe", b"[]", b"null", env("resp", {"req_id": "x"}, v=2),
    json.dumps({"v": 1, "type": "resp", "data": "x"}).encode(),
])
def test_bad_payload_ignored(h, setup, payload):
    _, dev, _, make_job = setup
    cmd = make_job(dev)
    h.handle(topic(dev, "resp"), payload, False)
    assert job(cmd).status == "sent"


def test_oversize_ignored(h, setup):
    _, dev, _, make_job = setup
    cmd = make_job(dev)
    big = env("resp", {"req_id": cmd, "ok": True, "pad": "x" * 70000})
    h.handle(topic(dev, "resp"), big, False)
    assert job(cmd).status == "sent"
    h.handle(topic(dev, "conn"), b"{" + b" " * 70000 + b"}", False)
    h.handle(topic(dev, "status"), env("status", {"state": "x", "pad": "x" * 70000}), False)
    d = Device.objects.get(id=dev.id)
    assert d.last_seen_at is None and d.last_status is None


def test_retained_ignored_for_jobs(h, setup):
    _, dev, _, make_job = setup
    cmd = make_job(dev)
    h.handle(topic(dev, "resp"), env("resp", {"req_id": cmd, "ok": True}), True)
    assert job(cmd).status == "sent"


def test_unknown_type_and_req_id_ignored(h, setup):
    _, dev, _, make_job = setup
    cmd = make_job(dev)
    h.handle(topic(dev, "event"), env("print.started", {"req_id": cmd, "filename": "x"}), False)
    h.handle(topic(dev, "event"), env("download.progress", {"req_id": "nope"}), False)
    h.handle(topic(dev, "event"), env("download.progress", {"req_id": 5}), False)
    h.handle(topic(dev, "resp"), env("download.progress", {"req_id": cmd}), False)
    assert job(cmd).status == "sent"


def test_unmatched_event_is_retried_until_job_exists(h, setup, clock):
    ws, dev, _, _ = setup
    cmd = uuid.uuid4().hex
    h.handle(topic(dev, "resp"), env("resp", {"req_id": cmd, "ok": True, "result": {"accepted": True}}), False)
    Job.objects.create(workspace=ws, device=dev, filename="b.gcode", action="print", cmd_id=cmd)
    h.tick(clock.t + 0.1)
    assert job(cmd).status == "sent"
    h.tick(clock.t + 0.6)
    assert job(cmd).status == "accepted"
    assert not h._retries


def test_unmatched_retries_are_bounded(h, setup, clock):
    _, dev, _, _ = setup
    h.handle(topic(dev, "resp"), env("resp", {"req_id": uuid.uuid4().hex, "ok": False}), False)
    assert len(h._retries) == 1
    h.tick(clock.t + 1)          # retry 1 fails -> schedules retry 2
    assert len(h._retries) == 1
    h.tick(clock.t + 1)          # not due yet at the same clock (due = clock + 2)
    clock.t += 10
    h.tick()
    clock.t += 10
    h.tick()
    assert not h._retries


def test_conn_updates_online_and_last_seen(h, setup):
    _, dev, other, _ = setup
    h.handle(topic(dev, "conn"), env("conn", {"online": True, "agent_version": "1"}), False)
    d = Device.objects.get(id=dev.id)
    assert d.online and d.last_seen_at is not None
    h.handle(topic(dev, "conn"), b'{"online": false}', False)      # will message shape
    assert not Device.objects.get(id=dev.id).online
    assert Device.objects.get(id=other.id).last_seen_at is None
    h.handle(f"{P}/d/{'0' * 26}/conn", env("conn", {"online": True}), False)     # unknown device


def test_retained_conn_sets_flag_only(h, setup):
    _, dev, _, _ = setup
    h.handle(topic(dev, "conn"), env("conn", {"online": True}), True)
    d = Device.objects.get(id=dev.id)
    assert d.online and d.last_seen_at is None


def test_event_updates_last_seen(h, setup):
    _, _, dev, _ = setup
    h.handle(topic(dev, "event"), env("klippy.state", {"klippy": "ready"}), False)
    assert Device.objects.get(id=dev.id).last_seen_at is not None


def test_handle_never_raises(h, setup, monkeypatch):
    _, dev, _, _ = setup

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(h, "_touch", boom)
    h.handle(topic(dev, "event"), env("klippy.state", {}), False)


# --- status throttling ----------------------------------------------------------------------------------

def test_status_throttled_but_state_change_writes(h, setup, clock):
    _, dev, _, _ = setup
    send = lambda state, **kw: h.handle(topic(dev, "status"), env("status", {"state": state, **kw}), False)
    send("standby", n=1)
    d = Device.objects.get(id=dev.id)
    assert d.last_status == {"state": "standby", "n": 1} and d.last_status_at and d.last_seen_at
    clock.t += 10
    send("standby", n=2)
    assert Device.objects.get(id=dev.id).last_status["n"] == 1
    clock.t += 1
    send("printing", n=3)                          # state changed: immediate
    assert Device.objects.get(id=dev.id).last_status["n"] == 3
    clock.t += 29
    send("printing", n=4)
    assert Device.objects.get(id=dev.id).last_status["n"] == 3
    clock.t += 1
    send("printing", n=5)                          # 30 s since last write
    assert Device.objects.get(id=dev.id).last_status["n"] == 5


def test_status_non_dict_data_ignored(h, setup):
    _, dev, _, _ = setup
    h.handle(topic(dev, "status"), json.dumps({"v": 1, "type": "status", "data": [1]}).encode(), False)
    assert Device.objects.get(id=dev.id).last_status is None


# --- notifications --------------------------------------------------------------------------------------

@pytest.fixture
def mailbox(settings):
    settings.EMAIL_ENABLED = True
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    return mail.outbox


def member(ws, email, role=Role.VIEWER, **flags):
    u = User.objects.create_user(email, "pw-long-enough-1", **flags)
    Membership.objects.create(workspace=ws, user=u, role=role)
    return u


def finished(h, dev, result, filename="benchy.gcode"):
    h.handle(topic(dev, "event"), env("print.finished", {"filename": filename, "result": result}), False)


def test_finished_goes_to_opted_in_members_of_that_workspace_only(h, setup, mailbox):
    ws, dev, _, _ = setup
    member(ws, "viewer@x.com")
    member(ws, "owner@x.com", Role.OWNER)
    member(ws, "off@x.com", notify_print_finished=False)
    member(ws, "inactive@x.com", is_active=False)
    other = Workspace.objects.create(name="o")
    member(other, "other@x.com")
    finished(h, dev, "complete", "my <b>file</b>.gcode")
    assert sorted(m.to[0] for m in mailbox) == ["owner@x.com", "viewer@x.com"]
    m = mailbox[0]
    assert "my <b>file</b>.gcode" in m.body and f"/printers/{dev.id}/" in m.body and "/accounts/settings/" in m.body
    html = m.alternatives[0][0]
    assert "my &lt;b&gt;file&lt;/b&gt;.gcode" in html and "<b>file</b>" not in html


def test_failed_and_cancelled_use_failed_flag(h, setup, mailbox, clock):
    ws, dev, _, _ = setup
    member(ws, "a@y.com", notify_print_failed=True, notify_print_finished=False)
    finished(h, dev, "error")
    assert len(mailbox) == 1 and "failed" in mailbox[0].subject
    clock.t += 601
    finished(h, dev, "cancelled")
    assert len(mailbox) == 2 and "cancelled" in mailbox[1].subject


def test_no_email_when_disabled_or_bad_result(h, setup, mailbox, settings):
    ws, dev, _, _ = setup
    member(ws, "a@y.com")
    finished(h, dev, "weird")
    assert not mailbox
    settings.EMAIL_ENABLED = False
    finished(h, dev, "complete")
    assert not mailbox


def test_notification_rate_limit(h, setup, mailbox, clock):
    ws, dev, other, _ = setup
    member(ws, "a@y.com")
    finished(h, dev, "complete")
    clock.t += 599
    finished(h, dev, "complete")
    assert len(mailbox) == 1
    finished(h, other, "complete")             # other device: own bucket
    assert len(mailbox) == 2
    clock.t += 2
    finished(h, dev, "complete")
    assert len(mailbox) == 3


def test_offline_notification_after_five_minutes_once(h, setup, mailbox, clock):
    ws, dev, _, _ = setup
    member(ws, "a@y.com", notify_printer_offline=True)
    member(ws, "b@y.com")                       # default: not opted in
    h.handle(topic(dev, "conn"), env("conn", {"online": True}), False)
    h.handle(topic(dev, "conn"), b'{"online": false}', False)
    clock.t += 299
    h.tick()
    assert not mailbox
    clock.t += 2
    h.tick()
    h.tick()
    clock.t += 1000
    h.tick()
    assert [m.to for m in mailbox] == [["a@y.com"]]
    assert dev.name in mailbox[0].subject


def test_offline_reset_when_back_online(h, setup, mailbox, clock):
    ws, dev, _, _ = setup
    member(ws, "a@y.com", notify_printer_offline=True)
    h.handle(topic(dev, "conn"), env("conn", {"online": True}), False)
    h.handle(topic(dev, "conn"), b'{"online": false}', False)
    clock.t += 200
    h.handle(topic(dev, "conn"), env("conn", {"online": True}), False)
    clock.t += 400
    h.tick()
    assert not mailbox
    h.handle(topic(dev, "conn"), b'{"online": false}', False)
    clock.t += 301
    h.tick()
    assert len(mailbox) == 1


# --- per-device rate (token bucket) and last_seen throttle ---------------------------------------------

def _count_parses(h, monkeypatch):
    """Records every message that got past the rate limit (into the parsing / DB path)."""
    seen = []
    real = h._handle

    def spy(topic_, payload, retained, attempt):
        seen.append(topic_)
        return real(topic_, payload, retained, attempt)
    monkeypatch.setattr(h, "_handle", spy)
    return seen


def test_token_bucket_burst_then_rate(h, setup, clock, monkeypatch, django_assert_num_queries):
    from apps.mqttbridge import handlers
    _, dev, other, _ = setup
    seen = _count_parses(h, monkeypatch)
    msg = env("klippy.state", {"klippy": "ready"})
    for _ in range(30):                                       # the burst
        h.handle(topic(dev, "event"), msg, False)
    assert len(seen) == 30
    with django_assert_num_queries(0):                        # excess is dropped before any DB work
        for _ in range(5):
            h.handle(topic(dev, "event"), msg, False)
    assert len(seen) == 30
    h.handle(topic(other, "event"), msg, False)               # another device is unaffected
    assert len(seen) == 31
    clock.t += 0.099                                          # just under one token (10/s)
    h.handle(topic(dev, "event"), msg, False)
    assert len(seen) == 31
    clock.t += 0.002                                          # now one token has accrued
    h.handle(topic(dev, "event"), msg, False)
    h.handle(topic(dev, "event"), msg, False)
    assert len(seen) == 32
    clock.t += 1.0                                            # 10 more
    for _ in range(11):
        h.handle(topic(dev, "event"), msg, False)
    assert len(seen) == 42
    clock.t += 3600                                           # refill caps at the burst
    for _ in range(31):
        h.handle(topic(dev, "event"), msg, False)
    assert len(seen) == 42 + handlers.DEVICE_BURST


def test_token_bucket_drop_logged_once_per_minute(h, setup, clock, caplog):
    _, dev, _, _ = setup
    msg = env("klippy.state", {})
    for _ in range(30):
        h.handle(topic(dev, "event"), msg, False)
    caplog.clear()
    for _ in range(50):
        h.handle(topic(dev, "event"), msg, False)
    drops = [r for r in caplog.records if "over its message rate" in r.getMessage()]
    assert len(drops) == 1
    clock.t += 59.9
    for _ in range(600):                                      # the bucket refills only to 30, then drops again
        h.handle(topic(dev, "event"), msg, False)
    assert len([r for r in caplog.records if "over its message rate" in r.getMessage()]) == 1
    clock.t += 0.1
    for _ in range(5):
        h.handle(topic(dev, "event"), msg, False)
    drops = [r for r in caplog.records if "over its message rate" in r.getMessage()]
    assert len(drops) == 2 and "dropped" in drops[1].getMessage()


def test_retries_and_bad_topics_do_not_use_tokens(h, setup, clock):
    _, dev, _, _ = setup
    for _ in range(100):
        h.handle(f"{P}/d/not-a-device/event", b"{}", False)
    assert not h._buckets
    h.handle(topic(dev, "resp"), env("resp", {"req_id": uuid.uuid4().hex, "ok": False}), False)
    assert h._retries
    tokens = h._buckets[str(dev.id)][0]
    h.tick(clock.t + 1)                                       # the retry runs without taking a token
    assert h._buckets[str(dev.id)][0] == tokens


def test_rate_state_is_pruned(h, setup, clock):
    from apps.mqttbridge import handlers
    _, dev, _, _ = setup
    for _ in range(40):
        h.handle(topic(dev, "event"), env("klippy.state", {}), False)
    assert h._buckets and h._drops and h._seen_written
    clock.t += handlers.PRUNE_EVERY_S
    h.tick()
    assert not h._buckets and not h._drops and not h._seen_written


def test_touch_throttled_to_once_per_30s(h, setup, clock, django_assert_num_queries):
    _, dev, _, _ = setup
    msg = env("klippy.state", {"klippy": "ready"})
    h.handle(topic(dev, "event"), msg, False)
    first = Device.objects.get(id=dev.id).last_seen_at
    assert first is not None
    clock.t += 29.9
    with django_assert_num_queries(0):
        h.handle(topic(dev, "event"), msg, False)
        h.handle(topic(dev, "conn"), env("conn", {"agent_version": "1"}), False)   # also a plain touch
    clock.t += 0.1
    with django_assert_num_queries(1):
        h.handle(topic(dev, "event"), msg, False)
    assert Device.objects.get(id=dev.id).last_seen_at > first


def test_touch_skipped_right_after_status_write(h, setup, clock, django_assert_num_queries):
    _, dev, _, _ = setup
    h.handle(topic(dev, "status"), env("status", {"state": "standby"}), False)   # writes last_seen_at too
    with django_assert_num_queries(0):
        h.handle(topic(dev, "event"), env("klippy.state", {}), False)


def test_touch_throttle_is_per_device(h, setup, clock):
    _, dev, other, _ = setup
    h.handle(topic(dev, "event"), env("klippy.state", {}), False)
    h.handle(topic(other, "event"), env("klippy.state", {}), False)
    assert Device.objects.get(id=other.id).last_seen_at is not None


# --- pointless retries ------------------------------------------------------------------------------------


@pytest.mark.parametrize("req_id", ["zz", "x" * 32, "A" * 32, uuid.uuid4().hex.upper(), uuid.uuid4().hex + "0"])
def test_req_id_that_cannot_be_a_job_is_neither_looked_up_nor_retried(h, setup, req_id, django_assert_num_queries):
    _, dev, _, _ = setup
    h._seen_written[str(dev.id)] = h.clock()                  # keep last-seen writes out of the count
    with django_assert_num_queries(0):
        h.handle(topic(dev, "resp"), env("resp", {"req_id": req_id, "ok": False}), False)
        h.handle(topic(dev, "event"), env("download.progress", {"req_id": req_id}), False)
        h.handle(topic(dev, "event"), env("download.finished", {"req_id": req_id, "ok": True}), False)
    assert not h._retries


@pytest.mark.parametrize("result", [{}, {"pong": True}, {"files": []}, None, {"accepted": False}])
def test_unmatched_browser_command_answer_not_retried(h, setup, result):
    _, dev, _, _ = setup
    data = {"req_id": uuid.uuid4().hex, "ok": True}
    if result is not None:
        data["result"] = result
    h.handle(topic(dev, "resp"), env("resp", data), False)
    assert not h._retries


@pytest.mark.parametrize("leaf,type_,data", [
    ("resp", "resp", {"ok": True, "result": {"accepted": True}}),
    ("resp", "resp", {"ok": False, "error": {"code": "busy"}}),
    ("event", "download.progress", {}),
    ("event", "download.finished", {"ok": True}),
])
def test_unmatched_job_reply_with_hex_id_is_retried(h, setup, leaf, type_, data):
    _, dev, _, _ = setup
    h.handle(topic(dev, leaf), env(type_, {"req_id": uuid.uuid4().hex, **data}), False)
    assert len(h._retries) == 1


# --- stale jobs -------------------------------------------------------------------------------------------


def _age(cmd, created_s=0, updated_s=0):
    from datetime import timedelta
    from django.utils import timezone
    now = timezone.now()
    Job.objects.filter(cmd_id=cmd).update(created_at=now - timedelta(seconds=created_s),
                                          updated_at=now - timedelta(seconds=updated_s))


def test_stale_jobs_fail_with_timeout(h, setup, clock):
    from apps.jobs.services import describe
    from apps.mqttbridge.handlers import TIMEOUT_DETAIL
    _, dev, _, make_job = setup
    old_sent, old_accepted, new_sent = make_job(dev), make_job(dev, status="accepted"), make_job(dev)
    silent, busy_dl = make_job(dev, status="downloading"), make_job(dev, status="downloading")
    done = make_job(dev, status="stored")
    for cmd in (old_sent, old_accepted):
        _age(cmd, created_s=181, updated_s=181)
    _age(new_sent, created_s=170, updated_s=170)
    _age(silent, created_s=3600, updated_s=1801)
    _age(busy_dl, created_s=3600, updated_s=1790)           # long scan/upload, still inside the 30 min window
    _age(done, created_s=3600, updated_s=3600)
    h.tick()
    for cmd in (old_sent, old_accepted, silent):
        j = job(cmd)
        assert j.status == "failed" and j.detail == TIMEOUT_DETAIL
        assert describe(j).startswith("The printer stopped answering.")
    assert job(new_sent).status == "sent" and job(busy_dl).status == "downloading" and job(done).status == "stored"


def test_late_reply_does_not_revive_a_timed_out_job(h, setup):
    _, dev, _, make_job = setup
    cmd = make_job(dev)
    _age(cmd, created_s=200)
    h.tick()
    h.handle(topic(dev, "resp"), env("resp", {"req_id": cmd, "ok": True, "result": {"accepted": True}}), False)
    h.handle(topic(dev, "event"), env("download.finished", {"req_id": cmd, "ok": True}), False)
    assert job(cmd).status == "failed" and not h._retries


def test_stale_check_runs_about_once_a_minute(h, setup, clock, django_assert_num_queries):
    _, dev, _, make_job = setup
    h.tick()                                                  # the first tick checks at once
    cmd = make_job(dev)
    _age(cmd, created_s=200)
    clock.t += 59
    with django_assert_num_queries(0):
        h.tick()
    assert job(cmd).status == "sent"
    clock.t += 1
    with django_assert_num_queries(2):
        h.tick()
    assert job(cmd).status == "failed"


def test_progress_keeps_a_long_download_alive(h, setup, clock):
    _, dev, _, make_job = setup
    cmd = make_job(dev, status="downloading")
    _age(cmd, created_s=3600, updated_s=30)
    before = job(cmd).updated_at
    h.handle(topic(dev, "event"), env("download.progress", {"req_id": cmd}), False)
    assert job(cmd).updated_at == before                      # refreshed at most once a minute
    _age(cmd, created_s=3600, updated_s=590)
    h.handle(topic(dev, "event"), env("download.progress", {"req_id": cmd}), False)
    h.tick()
    assert job(cmd).status == "downloading"
