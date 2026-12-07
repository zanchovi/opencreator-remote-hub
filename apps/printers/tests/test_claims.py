"""Printer-initiated pairing (PROTOCOL.md 1.3): claims, find/attach, poll."""
import base64
import hashlib
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from apps.core.ids import CODE_ALPHABET, sha256_hex
from apps.core.models import RateCounter
from apps.printers import claims
from apps.printers.claims import ClaimError, attach_claim, find_claim, purge_expired
from apps.printers.models import Device, PairingClaim
from apps.workspaces.models import Role

pytestmark = pytest.mark.django_db

CLAIMS = "/api/v1/devices/claims"


def post(client, url, body=None, **extra):
    return client.post(url, data=json.dumps(body if body is not None else {}), content_type="application/json", **extra)


def open_claim(client, body=None, ip="203.0.113.5"):
    r = post(client, CLAIMS, body if body is not None else {"name": "voron", "model": "Creator5Pro",
                                                            "agent_version": "1.0.0"},
             HTTP_X_FORWARDED_FOR=ip)
    assert r.status_code == 201, r.content
    return r.json()


def poll(client, claim_id, secret):
    return post(client, f"{CLAIMS}/{claim_id}/poll", {"claim_secret": secret})


def token(client, device_id, secret):
    basic = base64.b64encode(f"{device_id}:{secret}".encode()).decode()
    return client.post("/api/v1/devices/token", HTTP_AUTHORIZATION=f"Basic {basic}")


@pytest.fixture
def owner_ws(make_user, make_workspace):
    owner = make_user()
    viewer = make_user()
    ws = make_workspace("Print farm", [(owner, Role.OWNER), (viewer, Role.VIEWER)])
    return owner, viewer, ws


def test_claim_response_shape(client):
    c = open_claim(client)
    assert set(c) == {"claim_id", "claim_secret", "code", "expires_at", "poll_interval", "server_time", "add_url"}
    assert len(c["claim_secret"]) == 43 and c["poll_interval"] == 3
    code = c["code"]
    assert len(code) == 9 and code[4] == "-" and all(ch in CODE_ALPHABET for ch in code.replace("-", ""))
    assert 595 <= c["expires_at"] - c["server_time"] <= 600
    assert c["add_url"] == "http://localhost:8000/printers/add/"
    row = PairingClaim.objects.get(pk=c["claim_id"])
    # Only hashes are stored.
    assert row.code_hash == sha256_hex(code.replace("-", "")) and row.secret_hash == sha256_hex(c["claim_secret"])
    assert (row.name, row.model, row.agent_version, row.source_ip) == ("voron", "Creator5Pro", "1.0.0", "203.0.113.5")


def test_claim_not_cached(client):
    r = post(client, CLAIMS, {})
    assert r.status_code == 201 and r["Cache-Control"] == "no-store"


def test_full_flow_paired_once(client, owner_ws, broker):
    owner, viewer, ws = owner_ws
    c = open_claim(client)
    assert poll(client, c["claim_id"], c["claim_secret"]).json() == {"status": "waiting"}

    claim = find_claim(c["code"].lower().replace("-", " "))   # normalized
    assert claim is not None and claim.id == c["claim_id"]
    sv_before = {u.pk: u.session_version for u in (owner, viewer)}
    device = attach_claim(claim, ws, owner)
    assert (device.workspace_id, device.name, device.model, device.agent_version, device.pair_ip, device.added_by_id) == (
        ws.id, "voron", "Creator5Pro", "1.0.0", "203.0.113.5", owner.pk)
    assert device.secret_hash == ""
    # Members' MQTT access was revoked so their next token lists the device.
    for u in (owner, viewer):
        u.refresh_from_db()
        assert u.session_version == sv_before[u.pk] + 1
        assert ("ban", "username", f"u-{u.pk}-{sv_before[u.pk]}", 900) in broker.calls
    assert find_claim(c["code"]) is None    # attached: no longer open

    r = poll(client, c["claim_id"], c["claim_secret"])
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"status", "device_id", "device_secret", "mqtt_url", "topic_prefix", "workspace"}
    assert body["status"] == "paired" and body["device_id"] == device.id and body["workspace"] == "Print farm"
    assert body["topic_prefix"] == "ocr/v1" and len(body["device_secret"]) == 43
    device.refresh_from_db()
    assert device.secret_hash == sha256_hex(body["device_secret"])
    assert PairingClaim.objects.get(pk=c["claim_id"]).collected_at is not None   # kept until the first token

    # The credentials work, and the first token ends the pairing: the claim is gone.
    assert token(client, device.id, body["device_secret"]).status_code == 200
    assert not PairingClaim.objects.filter(pk=c["claim_id"]).exists()
    r2 = poll(client, c["claim_id"], c["claim_secret"])
    assert r2.status_code == 404 and r2.json() == {"error": {"code": "expired", "message": "claim expired or unknown"}}


def test_workspace_name_capped(client, make_user, make_workspace, broker):
    owner = make_user()
    ws = make_workspace("W" * 80, [(owner, Role.OWNER)])
    c = open_claim(client)
    attach_claim(find_claim(c["code"]), ws, owner)
    assert poll(client, c["claim_id"], c["claim_secret"]).json()["workspace"] == "W" * 80


@pytest.mark.parametrize("secret", ["wrong", "", "x" * 500, None, 5])
def test_wrong_secret(client, secret):
    c = open_claim(client)
    r = post(client, f"{CLAIMS}/{c['claim_id']}/poll", {"claim_secret": secret})
    assert r.status_code in (404, 400)
    assert r.json()["error"]["code"] in ("expired", "bad_request")


def test_wrong_secret_attached_claim_not_disclosed(client, owner_ws, broker):
    owner, _, ws = owner_ws
    c = open_claim(client)
    attach_claim(find_claim(c["code"]), ws, owner)
    assert poll(client, c["claim_id"], "nope").status_code == 404
    # The real agent still gets it.
    assert poll(client, c["claim_id"], c["claim_secret"]).json()["status"] == "paired"


def test_unknown_claim(client):
    assert poll(client, "0" * 26, "x").status_code == 404
    assert poll(client, "not-an-id", "x").status_code == 404


def test_expired_claim(client, owner_ws, broker):
    owner, _, ws = owner_ws
    c = open_claim(client)
    PairingClaim.objects.filter(pk=c["claim_id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert poll(client, c["claim_id"], c["claim_secret"]).status_code == 404
    assert find_claim(c["code"]) is None
    claim = PairingClaim.objects.get(pk=c["claim_id"])
    with pytest.raises(ClaimError):
        attach_claim(claim, ws, owner)
    assert not Device.objects.exists()


def test_attached_claim_pollable_5_min_past_expiry(client, owner_ws, broker):
    """Attached in the code's last second: the agent's last poll, made as the code expires, still collects it."""
    owner, _, ws = owner_ws
    c = open_claim(client)
    attach_claim(find_claim(c["code"]), ws, owner)
    PairingClaim.objects.filter(pk=c["claim_id"]).update(expires_at=timezone.now() - timedelta(minutes=4, seconds=50))
    assert poll(client, c["claim_id"], c["claim_secret"]).json()["status"] == "paired"


def test_attached_claim_404_over_5_min_past_expiry(client, owner_ws, broker):
    owner, _, ws = owner_ws
    c = open_claim(client)
    attach_claim(find_claim(c["code"]), ws, owner)
    PairingClaim.objects.filter(pk=c["claim_id"]).update(expires_at=timezone.now() - timedelta(minutes=5, seconds=1))
    assert poll(client, c["claim_id"], c["claim_secret"]).status_code == 404


def test_open_claim_404_right_after_expiry(client):
    c = open_claim(client)
    PairingClaim.objects.filter(pk=c["claim_id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert poll(client, c["claim_id"], c["claim_secret"]).status_code == 404


def test_lost_paired_response_repoll_rotates_secret(client, owner_ws, broker):
    """The "paired" answer got lost: the agent polls again and gets a fresh secret; only that one works."""
    owner, _, ws = owner_ws
    c = open_claim(client)
    device = attach_claim(find_claim(c["code"]), ws, owner)
    lost = poll(client, c["claim_id"], c["claim_secret"]).json()
    again = poll(client, c["claim_id"], c["claim_secret"]).json()
    assert lost["status"] == again["status"] == "paired" and lost["device_id"] == again["device_id"] == device.id
    assert again["device_secret"] != lost["device_secret"]
    assert token(client, device.id, lost["device_secret"]).status_code == 401
    assert token(client, device.id, again["device_secret"]).status_code == 200
    assert not PairingClaim.objects.filter(pk=c["claim_id"]).exists()
    assert token(client, device.id, again["device_secret"]).status_code == 200   # later tokens keep working


def test_repoll_after_first_token_is_404(client, owner_ws, broker):
    owner, _, ws = owner_ws
    c = open_claim(client)
    device = attach_claim(find_claim(c["code"]), ws, owner)
    body = poll(client, c["claim_id"], c["claim_secret"]).json()
    assert token(client, device.id, body["device_secret"]).status_code == 200
    assert poll(client, c["claim_id"], c["claim_secret"]).status_code == 404
    assert token(client, device.id, body["device_secret"]).status_code == 200    # and the secret was not rotated


def test_repoll_refused_once_device_seen_even_if_claim_lingers(client, owner_ws, broker):
    owner, _, ws = owner_ws
    c = open_claim(client)
    device = attach_claim(find_claim(c["code"]), ws, owner)
    body = poll(client, c["claim_id"], c["claim_secret"]).json()
    Device.objects.filter(pk=device.pk).update(last_seen_at=timezone.now())       # e.g. claim delete was missed
    assert poll(client, c["claim_id"], c["claim_secret"]).status_code == 404
    assert token(client, device.id, body["device_secret"]).status_code == 200


def test_collected_claim_repoll_window_is_one_hour(client, owner_ws, broker):
    owner, _, ws = owner_ws
    c = open_claim(client)
    attach_claim(find_claim(c["code"]), ws, owner)
    poll(client, c["claim_id"], c["claim_secret"])
    PairingClaim.objects.filter(pk=c["claim_id"]).update(collected_at=timezone.now() - timedelta(minutes=59))
    assert poll(client, c["claim_id"], c["claim_secret"]).json()["status"] == "paired"
    PairingClaim.objects.filter(pk=c["claim_id"]).update(collected_at=timezone.now() - timedelta(hours=1, seconds=1))
    assert poll(client, c["claim_id"], c["claim_secret"]).status_code == 404


def test_token_refused_if_secret_rotated_during_the_request(client, owner_ws, broker, monkeypatch):
    """A repeat poll that replaces the secret between the token request's check and its write wins: 401."""
    from apps.printers import api_views
    owner, _, ws = owner_ws
    c = open_claim(client)
    device = attach_claim(find_claim(c["code"]), ws, owner)
    body = poll(client, c["claim_id"], c["claim_secret"]).json()
    real = api_views._device_from_basic

    def racing(request):
        d = real(request)
        Device.objects.filter(pk=d.pk).update(secret_hash=sha256_hex("rotated"))
        return d
    monkeypatch.setattr(api_views, "_device_from_basic", racing)
    assert token(client, device.id, body["device_secret"]).status_code == 401
    device.refresh_from_db()
    assert device.last_seen_at is None and PairingClaim.objects.filter(pk=c["claim_id"]).exists()


def test_attach_race_one_wins(client, owner_ws, make_user, make_workspace, broker):
    owner, _, ws = owner_ws
    other = make_user()
    ws2 = make_workspace("Other", [(other, Role.OWNER)])
    c = open_claim(client)
    a = find_claim(c["code"])
    b = find_claim(c["code"])           # both users looked it up before either clicked Add
    d = attach_claim(a, ws, owner)
    with pytest.raises(ClaimError) as e:
        attach_claim(b, ws2, other)
    assert str(e.value) == claims.INVALID_CODE
    assert list(Device.objects.values_list("id", flat=True)) == [d.id]    # the loser's device rolled back
    assert PairingClaim.objects.get(pk=c["claim_id"]).device_id == d.id


def test_find_claim_rejects_garbage(client):
    open_claim(client)
    for code in ("", "ABCD", "ABCD-EFG!", "0000-0000", "x" * 1000):
        assert find_claim(code) is None


def test_poll_device_removed_before_collect(client, owner_ws, broker):
    owner, _, ws = owner_ws
    c = open_claim(client)
    d = attach_claim(find_claim(c["code"]), ws, owner)
    d.delete()                           # owner removed the printer; the claim cascades
    assert poll(client, c["claim_id"], c["claim_secret"]).status_code == 404


def test_sanitizing(client):
    c = open_claim(client, {"name": "  my\x00 printer\n‮ " + "x" * 100, "model": "bad model!",
                            "agent_version": "1.0.0;rm"})
    row = PairingClaim.objects.get(pk=c["claim_id"])
    assert row.name.startswith("my printer") and len(row.name) <= 64 and row.name.isprintable()
    assert row.model == "" and row.agent_version == ""
    c2 = open_claim(client, {}, ip="203.0.113.9")
    assert PairingClaim.objects.get(pk=c2["claim_id"]).name == "Printer"


@pytest.mark.parametrize("body,status", [
    ("[]", 400), ("not json", 400), (json.dumps({"name": 5}), 400), (json.dumps({"name": "x" * 5000}), 413),
])
def test_bad_bodies(client, body, status):
    r = client.post(CLAIMS, data=body, content_type="application/json")
    assert r.status_code == status and "error" in r.json()


def test_method_not_allowed(client):
    r = client.get(CLAIMS)
    assert r.status_code == 405 and r.json()["error"]["code"] == "method_not_allowed"


def test_csrf_exempt(client):
    from django.test import Client
    strict = Client(enforce_csrf_checks=True)
    assert post(strict, CLAIMS, {}).status_code == 201


def test_code_collision_retried(client, monkeypatch):
    first = open_claim(client)
    taken = first["code"].replace("-", "")
    seq = iter([taken, taken, "ABCDEFGH"])
    monkeypatch.setattr("apps.printers.api_views.new_code", lambda n: next(seq))
    c = open_claim(client, ip="203.0.113.77")
    assert c["code"] == "ABCD-EFGH"


def test_claim_rate_limit_per_ip(client):
    for _ in range(10):
        assert post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR="203.0.113.50").status_code == 201
    r = post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR="203.0.113.50")
    assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limited"
    assert post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR="203.0.113.51").status_code == 201


def test_claim_rate_limit_global(client, monkeypatch):
    from apps.printers import api_views
    real = api_views.hit
    monkeypatch.setattr(api_views, "hit", lambda key, limit, w: real(key, 2 if key == "claims:global" else limit, w))
    for i in range(2):
        assert post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR=f"203.0.113.{i}").status_code == 201
    assert post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR="203.0.113.99").status_code == 429


def test_poll_rate_limit(client):
    c = open_claim(client)
    for _ in range(120):
        assert poll(client, c["claim_id"], c["claim_secret"]).status_code == 200
    assert poll(client, c["claim_id"], c["claim_secret"]).status_code == 429


def test_purge_expired(client, owner_ws, broker):
    owner, _, ws = owner_ws
    old = timezone.now() - timedelta(hours=1, seconds=1)
    fresh_expired = timezone.now() - timedelta(minutes=30)
    c1 = open_claim(client)                        # expired long ago, never attached
    c2 = open_claim(client, ip="203.0.113.6")      # attached, never collected, expired long ago
    ghost = attach_claim(find_claim(c2["code"]), ws, owner)
    c3 = open_claim(client, ip="203.0.113.7")      # expired recently: kept
    c4 = open_claim(client, ip="203.0.113.8")      # open: kept
    PairingClaim.objects.filter(pk__in=[c1["claim_id"], c2["claim_id"]]).update(expires_at=old)
    PairingClaim.objects.filter(pk=c3["claim_id"]).update(expires_at=fresh_expired)
    paired = Device.objects.create(workspace=ws, name="real", secret_hash="a" * 64)
    assert purge_expired() == 2
    assert set(PairingClaim.objects.values_list("id", flat=True)) == {c3["claim_id"], c4["claim_id"]}
    assert not Device.objects.filter(pk=ghost.pk).exists()
    assert Device.objects.filter(pk=paired.pk).exists()
    assert purge_expired() == 0


def test_purge_keeps_attached_claim_inside_its_poll_window(client, owner_ws, broker):
    owner, _, ws = owner_ws
    c = open_claim(client)
    d = attach_claim(find_claim(c["code"]), ws, owner)
    PairingClaim.objects.filter(pk=c["claim_id"]).update(expires_at=timezone.now() - timedelta(minutes=4))
    assert purge_expired() == 0
    assert poll(client, c["claim_id"], c["claim_secret"]).json()["device_id"] == d.id


def test_purge_collected_claims(client, owner_ws, broker):
    """Collected an hour ago: a device that never fetched a token is revoked with its claim; one that did is kept
    (only the leftover claim goes); a recent collection is kept so the agent can still poll again."""
    owner, viewer, ws = owner_ws
    old = timezone.now() - timedelta(hours=1, seconds=1)
    devices = {}
    for name, ip in (("abandoned", "203.0.113.20"), ("used", "203.0.113.21"), ("recent", "203.0.113.22")):
        c = open_claim(client, ip=ip)
        devices[name] = (attach_claim(find_claim(c["code"]), ws, owner), c)
        assert poll(client, c["claim_id"], c["claim_secret"]).json()["status"] == "paired"
    PairingClaim.objects.filter(device__in=[devices["abandoned"][0], devices["used"][0]]).update(
        collected_at=old, expires_at=old)
    Device.objects.filter(pk=devices["used"][0].pk).update(last_seen_at=timezone.now())
    for u in (owner, viewer):
        u.refresh_from_db()
    sv = {u.pk: u.session_version for u in (owner, viewer)}
    broker.calls.clear()
    assert purge_expired() == 2
    abandoned = devices["abandoned"][0]
    assert not Device.objects.filter(pk=abandoned.pk).exists()
    assert any(call[:3] == ("ban", "clientid", f"dev-{abandoned.pk}") for call in broker.calls)
    for u in (owner, viewer):                                  # members' tokens no longer list it
        u.refresh_from_db()
        assert u.session_version == sv[u.pk] + 1
    assert Device.objects.filter(pk=devices["used"][0].pk).exists()
    assert list(PairingClaim.objects.values_list("device_id", flat=True)) == [devices["recent"][0].pk]
    assert purge_expired() == 0


# --- shared-capacity limits ----------------------------------------------------------------------------

@pytest.fixture
def rl_clock(monkeypatch):
    """Drives apps.core.ratelimit's windows: starts at the beginning of an hour."""
    now = {"t": 3600.0 * 500_000}
    monkeypatch.setattr("apps.core.ratelimit.time", SimpleNamespace(time=lambda: now["t"]))
    return now


@pytest.fixture
def hits(monkeypatch):
    from apps.printers import api_views
    calls, real = [], api_views.hit

    def spy(key, limit, window):
        calls.append((key, limit, window))
        return real(key, limit, window)
    monkeypatch.setattr(api_views, "hit", spy)
    return calls


def _rate_key(key, window):
    return hashlib.sha256(f"{window}:{key}".encode()).hexdigest()


def test_claim_rate_limit_per_ip_hourly(client, rl_clock):
    ip = "203.0.113.60"
    for minute in range(3):
        rl_clock["t"] += 60
        for _ in range(10):
            assert post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR=ip).status_code == 201
    rl_clock["t"] += 60
    r = post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR=ip)              # the 31st this hour
    assert r.status_code == 429 and r["Retry-After"] == "3600"
    assert post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR="203.0.113.61").status_code == 201
    rl_clock["t"] += 3600
    assert post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR=ip).status_code == 201


def test_claim_limits_and_global_budget(client, hits):
    assert post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR="203.0.113.62").status_code == 201
    assert hits == [("claims:ip:203.0.113.62", 10, 60), ("claims:ip-hour:203.0.113.62", 30, 3600),
                    ("claims:global", 5000, 3600)]


def test_claim_over_ip_limit_does_not_use_global_budget(client, hits):
    for _ in range(11):
        post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR="203.0.113.63")
    assert [k for k, _, _ in hits].count("claims:global") == 10


def test_claim_global_limit_boundary(client, monkeypatch):
    from apps.printers import api_views
    real = api_views.hit
    monkeypatch.setattr(api_views, "hit", lambda key, limit, w: real(key, 3 if key == "claims:global" else limit, w))
    for i in range(3):
        assert post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR=f"203.0.113.{100 + i}").status_code == 201
    r = post(client, CLAIMS, {}, HTTP_X_FORWARDED_FOR="203.0.113.199")
    assert r.status_code == 429 and r["Retry-After"] == "3600"


def test_poll_rate_limit_per_ip(client, rl_clock):
    ip = "203.0.113.70"
    for i in range(300):                         # distinct (unknown) ids: only the per-IP limit can trip
        assert post(client, f"{CLAIMS}/{i:026d}/poll", {"claim_secret": "x"},
                    HTTP_X_FORWARDED_FOR=ip).status_code == 404
    r = post(client, f"{CLAIMS}/{'1' * 26}/poll", {"claim_secret": "x"}, HTTP_X_FORWARDED_FOR=ip)
    assert r.status_code == 429 and r["Retry-After"] == "60"
    assert post(client, f"{CLAIMS}/{'1' * 26}/poll", {"claim_secret": "x"},
                HTTP_X_FORWARDED_FOR="203.0.113.71").status_code == 404
    rl_clock["t"] += 60
    assert post(client, f"{CLAIMS}/{'1' * 26}/poll", {"claim_secret": "x"},
                HTTP_X_FORWARDED_FOR=ip).status_code == 404


@pytest.mark.parametrize("bad", ["not-an-id", "A" * 26, "0" * 25, "0" * 27, "x" * 500])
def test_poll_invalid_id_creates_no_claim_rate_row(client, hits, bad):
    RateCounter.objects.all().delete()
    r = post(client, f"{CLAIMS}/{bad}/poll", {"claim_secret": "x"}, HTTP_X_FORWARDED_FOR="203.0.113.72")
    assert r.status_code == 404 and r.json()["error"]["code"] == "expired"
    assert hits == [("claims:poll:ip:203.0.113.72", 300, 60)]
    assert list(RateCounter.objects.values_list("key", flat=True)) == [
        _rate_key("claims:poll:ip:203.0.113.72", 60)]


def test_poll_existing_claim_is_limited_per_claim_after_ip(client, hits):
    c = open_claim(client)
    hits.clear()
    post(client, f"{CLAIMS}/{c['claim_id']}/poll", {"claim_secret": "x"}, HTTP_X_FORWARDED_FOR="203.0.113.73")
    assert hits == [("claims:poll:ip:203.0.113.73", 300, 60), (f"claims:poll:{c['claim_id']}", 120, 60)]


def test_poll_unknown_well_formed_ids_create_no_claim_rate_rows(client, hits):
    import random
    RateCounter.objects.all().delete()
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    for _ in range(50):
        claim_id = "".join(random.choice(alphabet) for _ in range(26))
        r = post(client, f"{CLAIMS}/{claim_id}/poll", {"claim_secret": "x"}, HTTP_X_FORWARDED_FOR="203.0.113.74")
        assert r.status_code == 404 and r.json()["error"]["code"] == "expired"
    assert RateCounter.objects.count() <= 1
    assert {k for k, _, _ in hits} == {"claims:poll:ip:203.0.113.74"}


def test_attach_refused_when_workspace_is_full(client, owner_ws, settings, broker, make_workspace):
    owner, _, ws = owner_ws
    settings.MAX_DEVICES_PER_WORKSPACE = 2
    Device.objects.create(workspace=ws, name="existing", secret_hash="a" * 64)
    c1 = open_claim(client)
    attach_claim(find_claim(c1["code"]), ws, owner)                   # the 2nd device: at the cap, allowed
    c2 = open_claim(client, ip="203.0.113.80")
    with pytest.raises(ClaimError) as e:
        attach_claim(find_claim(c2["code"]), ws, owner)
    assert str(e.value) == "This workspace already has the maximum number of printers (2)."
    assert Device.objects.filter(workspace=ws).count() == 2
    row = PairingClaim.objects.get(pk=c2["claim_id"])
    assert row.attached_at is None and row.device_id is None           # the claim is still open
    other = make_workspace("Other", [(owner, Role.OWNER)])
    assert attach_claim(find_claim(c2["code"]), other, owner).workspace_id == other.id


def test_attach_cap_counts_only_that_workspace(client, owner_ws, settings, broker, make_workspace):
    owner, _, ws = owner_ws
    settings.MAX_DEVICES_PER_WORKSPACE = 1
    other = make_workspace("Other", [(owner, Role.OWNER)])
    Device.objects.create(workspace=other, name="elsewhere", secret_hash="a" * 64)
    c = open_claim(client)
    assert attach_claim(find_claim(c["code"]), ws, owner).workspace_id == ws.id
