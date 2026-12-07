"""Revocation (PROTOCOL.md 1.5) and the EMQX admin client, with `requests` mocked by `responses`."""
import json
import time
from datetime import datetime, timezone

import pytest
import requests
import responses
from django.core.cache import cache

from apps.printers import broker_admin
from apps.printers.broker_admin import PENDING_KEY, BrokerAdmin
from apps.printers.models import Device
from apps.printers.revocation import revoke_device, revoke_user_mqtt
from apps.workspaces.models import Role

API = "http://emqx:18083"


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def rsps():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as r:
        yield r


def bodies(rsps, path="/api/v5/banned"):
    return [json.loads(c.request.body) for c in rsps.calls if c.request.url.endswith(path)]


# --- BrokerAdmin -------------------------------------------------------------------------------------


def test_ban_body_auth_and_until(rsps):
    rsps.post(f"{API}/api/v5/banned", json={}, status=200)
    assert BrokerAdmin().ban("clientid", "dev-1", 3600, "device removed") is True
    req = rsps.calls[0].request
    assert req.headers["Authorization"].startswith("Basic ")
    body = json.loads(req.body)
    assert (body["as"], body["who"], body["reason"]) == ("clientid", "dev-1", "device removed")
    until = datetime.strptime(body["until"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert 3590 < (until - datetime.now(timezone.utc)).total_seconds() <= 3600
    assert cache.get(PENDING_KEY) is None


def test_ban_already_exists_is_success(rsps):
    rsps.post(f"{API}/api/v5/banned", json={"code": "ALREADY_EXISTS"}, status=409)
    assert BrokerAdmin().ban("username", "u", 60, "r") is True
    assert cache.get(PENDING_KEY) is None


def test_failed_ban_is_queued_never_raises(rsps, caplog):
    rsps.post(f"{API}/api/v5/banned", body=requests.ConnectionError("down"))
    with caplog.at_level("ERROR"):
        assert BrokerAdmin().ban("username", "u-1-1", 900, "access changed") is False
    assert any("failed" in r.message for r in caplog.records)
    (entry,) = cache.get(PENDING_KEY)
    assert (entry["as"], entry["who"]) == ("username", "u-1-1")
    assert abs(entry["until_ts"] - (time.time() + 900)) < 5


def test_http_error_queued(rsps):
    rsps.post(f"{API}/api/v5/banned", status=500)
    assert BrokerAdmin().ban("clientid", "dev-x", 60, "r") is False
    assert len(cache.get(PENDING_KEY)) == 1


def test_down_broker_short_circuits(rsps):
    rsps.post(f"{API}/api/v5/banned", body=requests.ConnectTimeout("slow"))
    b = BrokerAdmin()
    for i in range(5):
        b.ban("username", f"u-{i}-1", 900, "r")
    b.kick("c")
    b.kick_username("u")
    assert len(rsps.calls) == 1                          # one timeout, not seven
    assert len(cache.get(PENDING_KEY)) == 5


def test_retry_pending(rsps):
    rsps.post(f"{API}/api/v5/banned", status=503)
    BrokerAdmin().ban("clientid", "dev-1", 3600, "device removed")
    BrokerAdmin().ban("username", "u-9-3", 900, "access changed")
    first_until = bodies(rsps)[0]["until"]
    # Still down: both stay.
    assert broker_admin.retry_pending() == 2
    # Back up: both succeed, each is followed by its kick.
    rsps.replace(responses.POST, f"{API}/api/v5/banned", json={}, status=200)
    rsps.delete(f"{API}/api/v5/clients/dev-1", status=204)
    rsps.get(f"{API}/api/v5/clients", json={"data": [{"clientid": "u-9-3-abcd"}]}, status=200)
    rsps.delete(f"{API}/api/v5/clients/u-9-3-abcd", status=204)
    assert broker_admin.retry_pending() == 0
    assert cache.get(PENDING_KEY) is None
    retried = bodies(rsps)[-2:]
    assert retried[0]["until"] == first_until                       # same absolute window
    urls = [c.request.url for c in rsps.calls]
    assert f"{API}/api/v5/clients/dev-1" in urls and f"{API}/api/v5/clients/u-9-3-abcd" in urls


def test_retry_drops_passed_window(rsps):
    rsps.post(f"{API}/api/v5/banned", status=503)
    BrokerAdmin().ban("clientid", "dev-1", 0, "r")
    BrokerAdmin().ban("clientid", "dev-2", 3600, "r")
    n = len(rsps.calls)
    assert broker_admin.retry_pending() == 1
    assert [e["who"] for e in cache.get(PENDING_KEY)] == ["dev-2"]
    assert len(rsps.calls) == n + 1                                  # dev-1 wasn't retried


def test_retry_keeps_entries_queued_meanwhile(rsps, monkeypatch):
    rsps.post(f"{API}/api/v5/banned", status=503)
    BrokerAdmin().ban("clientid", "dev-1", 3600, "r")
    rsps.replace(responses.POST, f"{API}/api/v5/banned", json={}, status=200)
    rsps.delete(f"{API}/api/v5/clients/dev-1", status=204)
    real_kick = BrokerAdmin.kick

    def kick_and_race(self, clientid):
        real_kick(self, clientid)
        BrokerAdmin()._queue({"as": "clientid", "who": "dev-2", "until": "x", "reason": "r"}, int(time.time()) + 60)
    monkeypatch.setattr(BrokerAdmin, "kick", kick_and_race)
    assert broker_admin.retry_pending() == 1
    assert [e["who"] for e in cache.get(PENDING_KEY)] == ["dev-2"]


def test_kick_404_ok_and_quoting(rsps, caplog):
    rsps.delete(f"{API}/api/v5/clients/a%2Fb%20c", status=404)
    with caplog.at_level("ERROR"):
        BrokerAdmin().kick("a/b c")
    assert rsps.calls[0].request.path_url == "/api/v5/clients/a%2Fb%20c"
    assert not caplog.records


def test_kick_username(rsps):
    rsps.get(f"{API}/api/v5/clients", json={"data": [{"clientid": "c1"}, {"clientid": "c2"}], "meta": {}})
    rsps.delete(f"{API}/api/v5/clients/c1", status=204)
    rsps.delete(f"{API}/api/v5/clients/c2", status=204)
    BrokerAdmin().kick_username("u-1-1")
    get = rsps.calls[0].request
    assert get.method == "GET" and "username=u-1-1" in get.url and "limit=100" in get.url
    assert [c.request.path_url for c in rsps.calls[1:]] == ["/api/v5/clients/c1", "/api/v5/clients/c2"]


def test_never_raises(rsps):
    rsps.post(f"{API}/api/v5/banned", body=requests.ReadTimeout("slow"))
    rsps.delete(f"{API}/api/v5/clients/x", body=ValueError("weird"))
    rsps.get(f"{API}/api/v5/clients", json=["not", "a", "dict"])
    BrokerAdmin().ban("clientid", "x", 1, "r")
    BrokerAdmin().kick("x")
    BrokerAdmin().kick_username("x")


# --- revocation --------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_revoke_user_mqtt_bumps_and_bans_old_username(rsps, make_user):
    u = make_user()
    rsps.post(f"{API}/api/v5/banned", json={}, status=200)
    rsps.get(f"{API}/api/v5/clients", json={"data": [{"clientid": f"u-{u.pk}-1-deadbeef"}]})
    rsps.delete(f"{API}/api/v5/clients/u-{u.pk}-1-deadbeef", status=204)
    revoke_user_mqtt([u, u])                               # duplicates collapse
    assert u.session_version == 2                          # in-memory copy updated too
    u.refresh_from_db()
    assert u.session_version == 2
    (ban,) = bodies(rsps)
    assert (ban["as"], ban["who"], ban["reason"]) == ("username", f"u-{u.pk}-1", "access changed")
    until = datetime.strptime(ban["until"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert 890 < (until - datetime.now(timezone.utc)).total_seconds() <= 900
    assert any(c.request.method == "DELETE" for c in rsps.calls)
    revoke_user_mqtt([u.pk])
    u.refresh_from_db()
    assert u.session_version == 3 and bodies(rsps)[-1]["who"] == f"u-{u.pk}-2"


@pytest.mark.django_db
def test_revoke_user_mqtt_broker_down(rsps, make_user):
    a, b = make_user(), make_user()
    rsps.post(f"{API}/api/v5/banned", body=requests.ConnectionError("down"))
    revoke_user_mqtt([a, b])                               # never raises
    for u in (a, b):
        u.refresh_from_db()
        assert u.session_version == 2
    assert sorted(e["who"] for e in cache.get(PENDING_KEY)) == sorted([f"u-{a.pk}-1", f"u-{b.pk}-1"])


@pytest.mark.django_db
def test_revoke_user_mqtt_deleted_user(broker):
    revoke_user_mqtt(["0" * 26])
    assert broker.calls == []


@pytest.mark.django_db
def test_revoke_device(broker, make_user, make_workspace):
    owner, op, outsider = make_user(), make_user(), make_user()
    ws = make_workspace("Farm", [(owner, Role.OWNER), (op, Role.OPERATOR)])
    make_workspace("Other", [(outsider, Role.OWNER)])
    d = Device.objects.create(workspace=ws, name="p", secret_hash="a" * 64)
    revoke_device(d)
    assert not Device.objects.filter(pk=d.pk).exists()
    assert broker.calls[:3] == [("ban", "clientid", f"dev-{d.id}", 3600), ("ban", "username", d.id, 3600),
                                ("kick", f"dev-{d.id}")]
    banned_users = {c[2] for c in broker.calls if c[0] == "ban" and c[2].startswith("u-")}
    assert banned_users == {f"u-{owner.pk}-1", f"u-{op.pk}-1"}
    outsider.refresh_from_db()
    assert outsider.session_version == 1
