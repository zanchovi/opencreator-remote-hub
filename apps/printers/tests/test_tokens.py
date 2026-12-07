"""Device token (1.4), DELETE /devices/self (1.5), GET /mqtt/token (6.1), JWKS (1.1), claims (1.2)."""
import base64
import time

import jwt
import pytest
from django.test import Client

from apps.core.ids import sha256_hex
from apps.printers.models import Device
from apps.printers.tokens import AUD_MQTT, mint_hub_token
from apps.printers.tests.conftest import login
from apps.workspaces.models import Membership, Role

pytestmark = pytest.mark.django_db

P = "ocr/v1"
ISS = "http://localhost:8000"


def jwks_decode(client, token):
    """Verify like the broker: key from the published JWKS by kid, ES256 only, iss + aud."""
    r = client.get("/.well-known/jwks.json")
    assert r.status_code == 200
    keys = {k["kid"]: jwt.PyJWK(k) for k in r.json()["keys"]}
    kid = jwt.get_unverified_header(token)["kid"]
    return jwt.decode(token, keys[kid].key, algorithms=["ES256"], audience=AUD_MQTT, issuer=ISS,
                      options={"require": ["exp", "iat", "sub", "aud", "iss", "jti"]})


def basic(device_id, secret):
    return {"HTTP_AUTHORIZATION": "Basic " + base64.b64encode(f"{device_id}:{secret}".encode()).decode()}


@pytest.fixture
def device(make_user, make_workspace):
    owner = make_user()
    ws = make_workspace("Farm", [(owner, Role.OWNER)])
    d = Device.objects.create(workspace=ws, name="p1", secret_hash=sha256_hex("s3cret"))
    return d


def test_jwks(client):
    r = client.get("/.well-known/jwks.json")
    assert r["Cache-Control"] == "public, max-age=60"
    (jwk,) = r.json()["keys"]
    assert (jwk["kty"], jwk["crv"], jwk["alg"], jwk["use"]) == ("EC", "P-256", "ES256", "sig")
    assert set(jwk) == {"kty", "crv", "x", "y", "kid", "alg", "use"}


def test_device_token(client, device):
    r = client.post("/api/v1/devices/token", **basic(device.id, "s3cret"))
    assert r.status_code == 200, r.content
    body = r.json()
    assert set(body) == {"token", "expires_in", "expires_at", "server_time", "mqtt_url", "username", "client_id",
                         "topic_prefix"}
    assert body["expires_in"] == 3600 and body["expires_at"] - body["server_time"] in (3599, 3600)
    assert body["username"] == device.id and body["client_id"] == f"dev-{device.id}"
    assert body["mqtt_url"] == "wss://localhost/mqtt" and body["topic_prefix"] == P
    claims = jwks_decode(client, body["token"])
    assert claims["sub"] == f"device:{device.id}" and claims["exp"] == body["expires_at"]
    assert claims["clientid"] == body["client_id"] and claims["username"] == body["username"]
    assert claims["exp"] - claims["iat"] == 3600
    pub = {(r["action"], r["topic"]) for r in claims["acl"]}
    assert pub == {("publish", f"{P}/d/{device.id}/{leaf}") for leaf in ("status", "conn", "event", "resp")} | {
        ("subscribe", f"{P}/d/{device.id}/cmd")}
    assert all(r["permission"] == "allow" for r in claims["acl"])
    device.refresh_from_db()
    assert device.last_seen_at is not None
    assert r["Cache-Control"] == "no-store"


@pytest.mark.parametrize("header", [
    None, "Bearer x", "Basic", "Basic !!!", "Basic " + base64.b64encode(b"nocolon").decode(),
    "Basic " + base64.b64encode(b":secret").decode(), "Basic " + base64.b64encode(b"id:").decode(),
    "Basic " + base64.b64encode(b"x" * 27 + b":s").decode(), "Basic " + "A" * 600,
    "Basic " + base64.b64encode(b"\xff\xfe:x").decode(),
])
def test_basic_auth_malformed(client, device, header):
    extra = {"HTTP_AUTHORIZATION": header} if header else {}
    r = client.post("/api/v1/devices/token", **extra)
    assert r.status_code == 401
    assert r.json() == {"error": {"code": "unauthorized", "message": "invalid credentials"}}
    assert r["WWW-Authenticate"] == "Basic"


def test_basic_auth_wrong_secret_unknown_device_and_secretless(client, device):
    assert client.post("/api/v1/devices/token", **basic(device.id, "wrong")).status_code == 401
    assert client.post("/api/v1/devices/token", **basic("0" * 26, "s3cret")).status_code == 401
    pending = Device.objects.create(workspace=device.workspace, name="p2", secret_hash="")
    assert client.post("/api/v1/devices/token", **basic(pending.id, "")).status_code == 401
    assert client.post("/api/v1/devices/token", **basic(pending.id, "anything")).status_code == 401
    # A secret equal to the dummy hash's preimage never authenticates a secretless device.
    assert client.post("/api/v1/devices/token", **basic(pending.id, "ocr-dummy-device-secret")).status_code == 401


def test_token_rate_limit_per_device(client, device):
    for i in range(30):
        r = client.post("/api/v1/devices/token", HTTP_X_FORWARDED_FOR=f"203.0.113.{i}", **basic(device.id, "s3cret"))
        assert r.status_code == 200
    r = client.post("/api/v1/devices/token", HTTP_X_FORWARDED_FOR="203.0.113.200", **basic(device.id, "s3cret"))
    assert r.status_code == 429


def test_token_rate_limit_per_ip(client, device):
    for i in range(60):
        r = client.post("/api/v1/devices/token", HTTP_X_FORWARDED_FOR="203.0.113.1", **basic(f"{i:026d}", "x"))
        assert r.status_code == 401
    r = client.post("/api/v1/devices/token", HTTP_X_FORWARDED_FOR="203.0.113.1", **basic(device.id, "s3cret"))
    assert r.status_code == 429


def test_delete_self_revokes(make_user, make_workspace, broker):
    client = Client(enforce_csrf_checks=True)          # agent endpoint: no CSRF
    owner, viewer = make_user(), make_user()
    ws = make_workspace("Farm", [(owner, Role.OWNER), (viewer, Role.VIEWER)])
    d = Device.objects.create(workspace=ws, name="p1", secret_hash=sha256_hex("s3cret"))
    r = client.delete("/api/v1/devices/self", **basic(d.id, "s3cret"))
    assert r.status_code == 204
    assert not Device.objects.filter(pk=d.pk).exists()
    assert ("ban", "clientid", f"dev-{d.id}", 3600) in broker.calls
    assert ("ban", "username", d.id, 3600) in broker.calls
    assert ("kick", f"dev-{d.id}") in broker.calls
    for u in (owner, viewer):
        assert ("ban", "username", f"u-{u.pk}-1", 900) in broker.calls
        u.refresh_from_db()
        assert u.session_version == 2
    # Credentials no longer work.
    assert client.post("/api/v1/devices/token", **basic(d.id, "s3cret")).status_code == 401


def test_delete_self_bad_auth(client, device, broker):
    assert client.delete("/api/v1/devices/self", **basic(device.id, "nope")).status_code == 401
    assert Device.objects.filter(pk=device.pk).exists() and broker.calls == []


def test_hub_token():
    token, expires_at, expires_in, username, clientid = mint_hub_token()
    claims = jwt.decode(token, options={"verify_signature": False})
    assert claims["sub"] == "hub" and username == "hub" and clientid.startswith("hub-admin-")
    assert claims["aud"] == AUD_MQTT and claims["iss"] == ISS and expires_in == 3600
    assert {"permission": "allow", "action": "publish", "topic": f"{P}/d/+/cmd", "retain": False} in claims["acl"]


# --- /mqtt/token -------------------------------------------------------------------------------------


@pytest.fixture
def tenancy(make_user, make_workspace):
    """alice: owner of A, viewer of B, operator of C. mallory: owner of M only."""
    alice, bob, mallory = make_user(), make_user(), make_user()
    a = make_workspace("A", [(alice, Role.OWNER)])
    b = make_workspace("B", [(bob, Role.OWNER), (alice, Role.VIEWER)])
    c = make_workspace("C", [(bob, Role.OWNER), (alice, Role.OPERATOR)])
    m = make_workspace("M", [(mallory, Role.OWNER)])
    devs = {k: Device.objects.create(workspace=w, name=f"dev-{k}", secret_hash="a" * 64)
            for k, w in {"a": a, "b": b, "c": c, "m": m}.items()}
    return alice, mallory, devs


def test_mqtt_token_roles(client, tenancy):
    alice, _, devs = tenancy
    login(client, alice)
    r = client.get("/api/v1/mqtt/token")
    assert r.status_code == 200, r.content
    body = r.json()
    assert set(body) == {"token", "expires_in", "expires_at", "server_time", "ws_url", "username", "client_id",
                         "topic_prefix", "devices"}
    assert body["username"] == f"u-{alice.pk}-1" and body["client_id"].startswith(f"u-{alice.pk}-1-")
    assert len(body["client_id"]) == len(body["username"]) + 9
    assert body["ws_url"] == "wss://localhost/mqtt" and body["expires_in"] == 900
    assert abs(body["server_time"] - time.time()) < 5
    listed = {d["device_id"]: d for d in body["devices"]}
    assert set(listed) == {devs["a"].id, devs["b"].id, devs["c"].id}          # never mallory's
    assert listed[devs["a"].id] == {"device_id": devs["a"].id, "name": "dev-a", "workspace_id": devs["a"].workspace_id,
                                    "can_command": True}
    assert listed[devs["b"].id]["can_command"] is False
    assert listed[devs["c"].id]["can_command"] is True

    claims = jwks_decode(client, body["token"])
    assert claims["sub"] == f"user:{alice.pk}"
    assert claims["username"] == body["username"] and claims["clientid"] == body["client_id"]
    rules = claims["acl"]
    pubs = {r["topic"] for r in rules if r["action"] == "publish"}
    subs = {r["topic"] for r in rules if r["action"] == "subscribe"}
    assert pubs == {f"{P}/d/{devs['a'].id}/cmd", f"{P}/d/{devs['c'].id}/cmd"}   # viewer of B can't command
    assert all(r.get("retain") is False for r in rules if r["action"] == "publish")
    for k in ("a", "b", "c"):
        assert {f"{P}/d/{devs[k].id}/{leaf}" for leaf in ("status", "conn", "event", "resp")} <= subs
    assert not any(devs["m"].id in r["topic"] for r in rules)
    assert not any("+" in r["topic"] or "#" in r["topic"] for r in rules)
    assert not any(r["topic"].endswith("/cmd") for r in rules if r["action"] == "subscribe")


def test_mqtt_token_role_change_reflected(client, tenancy):
    alice, _, devs = tenancy
    Membership.objects.filter(user=alice, workspace_id=devs["b"].workspace_id).update(role=Role.OPERATOR)
    login(client, alice)
    body = client.get("/api/v1/mqtt/token").json()
    assert all(d["can_command"] for d in body["devices"])


def test_mqtt_token_non_member(client, tenancy):
    _, mallory, devs = tenancy
    login(client, mallory)
    body = client.get("/api/v1/mqtt/token").json()
    assert [d["device_id"] for d in body["devices"]] == [devs["m"].id]
    claims = jwks_decode(client, body["token"])
    assert all(devs["m"].id in r["topic"] for r in claims["acl"])


def test_mqtt_token_no_memberships(client, make_user):
    u = make_user()
    login(client, u)
    body = client.get("/api/v1/mqtt/token").json()
    assert body["devices"] == [] and jwks_decode(client, body["token"])["acl"] == []


def test_mqtt_token_uses_fresh_session_version(client, tenancy, broker):
    from apps.printers.revocation import revoke_user_mqtt
    alice, _, _ = tenancy
    login(client, alice)
    revoke_user_mqtt([alice.pk])          # bumped behind the session's back
    assert client.get("/api/v1/mqtt/token").json()["username"] == f"u-{alice.pk}-2"


def test_mqtt_token_anonymous(client):
    r = client.get("/api/v1/mqtt/token")
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthorized"


def test_mqtt_token_post_not_allowed(client, make_user):
    login(client, make_user())
    assert client.post("/api/v1/mqtt/token").status_code == 405


def test_mqtt_token_rate_limit(client, make_user):
    login(client, make_user())
    for _ in range(30):
        assert client.get("/api/v1/mqtt/token").status_code == 200
    assert client.get("/api/v1/mqtt/token").status_code == 429
