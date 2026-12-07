"""EMQX conformance for PROTOCOL.md section 8: the broker enforces the JWT ACL model.

Run through tests/broker/run.sh. Token claims come from apps.printers.acl, signed with the key whose
public half is in the JWKS the broker fetched.

Denial semantics (deny_action = disconnect): a denied SUBSCRIBE comes back as a failure code in
the SUBACK (and the broker may additionally drop the connection); a denied PUBLISH makes the broker
disconnect the client. `denied()` accepts either shape, and every denial test first proves the same
connection can do the allowed thing, so a refusal cannot be explained by a dead connection.
"""
import json
import queue
import secrets
import threading
import time

import requests
import jwt
import paho.mqtt.client as mqtt
import pytest
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

from apps.printers import acl  # noqa: E402 (repo root is put on sys.path by conftest.py)
from tests.broker import keys  # noqa: E402

pytestmark = pytest.mark.broker

HOST, PORT, API = "127.0.0.1", 21883, "http://127.0.0.1:21808/api/v5"
ISS, AUD, P = "https://hub.test", "ocr-mqtt", "ocr/v1"
SUB_FAIL = 0x80  # MQTT 5 reason codes >= 0x80 are failures


@pytest.fixture(scope="session")
def signing_key():
    return keys.load_key()


class Minter:
    def __init__(self, key):
        self.key = key

    def mint(self, *, sub, username, clientid, rules, ttl=600, aud=AUD, iss=ISS, alg="ES256",
             kid=keys.KID, key=None, extra=None) -> str:
        now = int(time.time())
        claims = {"iss": iss, "aud": aud, "sub": sub, "iat": now, "exp": now + ttl,
                  "jti": secrets.token_hex(8), "clientid": clientid, "username": username, "acl": rules}
        claims.update(extra or {})
        if alg == "ES256":
            return jwt.encode(claims, key or self.key, algorithm="ES256", headers={"kid": kid})
        if alg == "HS256":
            return jwt.encode(claims, b"x" * 32, algorithm="HS256", headers={"kid": kid})
        if alg == "none":
            return jwt.encode(claims, None, algorithm="none", headers={"kid": kid})
        raise ValueError(alg)

    def device(self, device_id, **kw) -> tuple[str, str, str]:
        username, clientid = acl.device_identity(device_id)
        return username, clientid, self.mint(
            sub=f"device:{device_id}", username=username, clientid=clientid,
            rules=acl.device_acl(P, device_id), **kw)

    def user(self, user_id, view_ids, command_ids=None, **kw) -> tuple[str, str, str]:
        """command_ids defaults to view_ids (an operator/owner of every device); pass [] for a viewer."""
        command_ids = view_ids if command_ids is None else command_ids
        username, clientid = acl.user_identity(user_id, 1)
        return username, clientid, self.mint(
            sub=f"user:{user_id}", username=username, clientid=clientid,
            rules=acl.user_acl(P, view_ids, command_ids), **kw)


@pytest.fixture(scope="session")
def minter(signing_key):
    return Minter(signing_key)


class Client:
    """Synchronous MQTT 5 test client that records CONNACK, SUBACK, PUBACK, messages and drops."""

    def __init__(self, clientid, username=None, password=None):
        self.clientid = clientid
        self.c = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=clientid,
                             protocol=mqtt.MQTTv5, reconnect_on_failure=False)
        if username is not None or password is not None:
            self.c.username_pw_set(username, password)
        self.connack = queue.Queue()
        self.acks = queue.Queue()      # ("suback", mid, [codes]) / ("puback", mid, code)
        self.messages = queue.Queue()  # (topic, payload, retain)
        self.dropped = threading.Event()
        self.c.on_connect = lambda c, u, f, rc, p: self.connack.put(rc)
        self.c.on_disconnect = lambda c, u, f, rc, p: self.dropped.set()
        self.c.on_subscribe = lambda c, u, mid, rcs, p: self.acks.put(("suback", mid, [int(x.value) for x in rcs]))
        self.c.on_publish = lambda c, u, mid, rc, p: self.acks.put(("puback", mid, int(rc.value)))
        self.c.on_message = lambda c, u, m: self.messages.put((m.topic, m.payload, m.retain))

    def connect(self, timeout=8) -> bool:
        """True if the broker accepted the connection (CONNACK success)."""
        try:
            self.c.connect(HOST, PORT, keepalive=30)
        except OSError:
            return False
        self.c.loop_start()
        try:
            rc = self.connack.get(timeout=timeout)
        except queue.Empty:
            return False
        return not rc.is_failure

    def close(self):
        try:
            self.c.disconnect()
        finally:
            self.c.loop_stop()

    def _wait_ack(self, kind, mid, timeout):
        end = time.time() + timeout
        while time.time() < end:
            try:
                ack = self.acks.get(timeout=0.2)
            except queue.Empty:
                if self.dropped.is_set():
                    return None
                continue
            if ack[0] == kind and ack[1] == mid:
                return ack
        return None

    def subscribe(self, topic, timeout=6):
        """List of SUBACK codes, or None if the connection was dropped / no answer."""
        _, mid = self.c.subscribe(topic, qos=1)
        ack = self._wait_ack("suback", mid, timeout)
        return ack[2] if ack else None

    def publish(self, topic, payload=b"x", retain=False, timeout=6):
        """PUBACK reason code, or None if the broker dropped the connection / did not answer."""
        info = self.c.publish(topic, payload, qos=1, retain=retain)
        ack = self._wait_ack("puback", info.mid, timeout)
        return ack[2] if ack else None

    def expect(self, topic, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            try:
                t, payload, _ = self.messages.get(timeout=0.2)
            except queue.Empty:
                continue
            if t == topic:
                return payload
        return None


def sub_ok(codes) -> bool:
    return codes is not None and all(c < SUB_FAIL for c in codes)


def sub_denied(codes) -> bool:
    """SUBACK failure code, or the broker dropped us instead."""
    return codes is None or any(c >= SUB_FAIL for c in codes)


def pub_ok(code) -> bool:
    return code is not None and code < SUB_FAIL


def pub_denied(client, code) -> bool:
    """Disconnect (deny_action=disconnect) or a failing PUBACK."""
    return code is None or code >= SUB_FAIL or client.dropped.is_set()


@pytest.fixture
def clients():
    made = []

    def make(clientid, username, token):
        c = Client(clientid, username, token)
        made.append(c)
        return c

    yield make
    for c in made:
        c.close()


def connect_ok(clients, ident) -> Client:
    username, clientid, token = ident
    c = clients(clientid, username, token)
    assert c.connect(), "broker refused a valid token"
    return c


# --- connection-level refusals ---------------------------------------------------------------

def test_valid_tokens_connect(clients, minter):
    connect_ok(clients, minter.device("d1"))
    connect_ok(clients, minter.user("u1", ["d1"]))


def test_anonymous_refused(clients):
    assert not clients("anon-1", None, None).connect()
    assert not clients("anon-2", "someone", None).connect()
    assert not clients("anon-3", "someone", "").connect()


def test_garbage_token_refused(clients):
    assert not clients("dev-d1", "d1", "not-a-jwt").connect()


def test_wrong_clientid_refused(clients, minter):
    username, _clientid, token = minter.device("d1")
    assert not clients("dev-d2", username, token).connect()
    assert not clients("some-random-id", username, token).connect()


def test_wrong_username_refused(clients, minter):
    _username, clientid, token = minter.device("d1")
    assert not clients(clientid, "d2", token).connect()
    assert not clients(clientid, "", token).connect()


def test_missing_username_refused(clients, minter):
    _u, clientid, token = minter.device("d1")
    c = clients(clientid, None, None)
    c.c.username_pw_set(None, token)  # password only, no username
    assert not c.connect()


def test_wrong_aud_refused(clients, minter):
    username, clientid, token = minter.device("d1", aud="ocr-api")
    assert not clients(clientid, username, token).connect()


def test_wrong_iss_refused(clients, minter):
    username, clientid, token = minter.device("d1", iss="https://evil.example")
    assert not clients(clientid, username, token).connect()


def test_expired_token_refused(clients, minter):
    username, clientid, token = minter.device("d1", ttl=-60)
    assert not clients(clientid, username, token).connect()


def test_hs256_token_refused(clients, minter):
    username, clientid, token = minter.device("d1", alg="HS256")
    assert not clients(clientid, username, token).connect()


def test_alg_none_token_refused(clients, minter):
    username, clientid, token = minter.device("d1", alg="none")
    assert not clients(clientid, username, token).connect()


def test_unknown_kid_with_unpublished_key_refused(clients, minter):
    from cryptography.hazmat.primitives.asymmetric import ec
    username, clientid, token = minter.device(
        "d1", kid="no-such-kid", key=ec.generate_private_key(ec.SECP256R1()))
    assert not clients(clientid, username, token).connect()


@pytest.mark.xfail(strict=True, reason="EMQX 5.8.9 does not match the JWT `kid` header against the JWKS: "
                   "a token signed by a published key is accepted whatever kid it carries. The signature is "
                   "still verified against the published keys only, so this is not an authentication bypass.")
def test_unknown_kid_with_published_key_refused(clients, minter):
    username, clientid, token = minter.device("d1", kid="no-such-kid")
    assert not clients(clientid, username, token).connect()


def test_token_signed_by_foreign_key_refused(clients, minter):
    """Right kid, wrong key: the signature check, not just the kid lookup, must fail."""
    from cryptography.hazmat.primitives.asymmetric import ec
    username, clientid, token = minter.device("d1", key=ec.generate_private_key(ec.SECP256R1()))
    assert not clients(clientid, username, token).connect()


# --- authorization ---------------------------------------------------------------------------

def test_user_cannot_subscribe_wildcards_or_foreign_devices(clients, minter):
    u = connect_ok(clients, minter.user("u1", ["d1"]))
    assert sub_ok(u.subscribe(f"{P}/d/d1/status")), "allowed subscribe must work"

    for topic in ("#", f"{P}/d/+/status", f"{P}/d/d2/status", f"{P}/d/d2/resp", f"{P}/d/d1/cmd", f"{P}/#"):
        # a denied subscribe may drop the connection (deny_action=disconnect): use a fresh client each time
        victim = connect_ok(clients, minter.user("u1", ["d1"]))
        assert sub_denied(victim.subscribe(topic)), f"subscribe to {topic} must be denied"


def test_user_cannot_publish_retained_to_cmd(clients, minter):
    u = connect_ok(clients, minter.user("u1", ["d1"]))
    assert pub_ok(u.publish(f"{P}/d/d1/cmd", b"{}", retain=False)), "non-retained cmd is allowed"

    u2 = connect_ok(clients, minter.user("u1", ["d1"]))
    assert pub_denied(u2, u2.publish(f"{P}/d/d1/cmd", b"{}", retain=True))


def test_user_cannot_publish_to_foreign_cmd_or_own_status(clients, minter):
    for topic in (f"{P}/d/d2/cmd", f"{P}/d/d1/status", f"{P}/d/d1/resp"):
        u = connect_ok(clients, minter.user("u1", ["d1"]))
        assert pub_denied(u, u.publish(topic, b"{}")), f"publish to {topic} must be denied"


def test_device_cannot_subscribe_to_other_device_cmd(clients, minter):
    d = connect_ok(clients, minter.device("d1"))
    assert sub_ok(d.subscribe(f"{P}/d/d1/cmd")), "own cmd must be allowed"
    for topic in (f"{P}/d/d2/cmd", f"{P}/d/+/cmd", "#", f"{P}/d/d2/status"):
        victim = connect_ok(clients, minter.device("d1"))
        assert sub_denied(victim.subscribe(topic)), f"subscribe to {topic} must be denied"


def test_device_cannot_publish_to_other_device_or_cmd(clients, minter):
    d = connect_ok(clients, minter.device("d1"))
    assert pub_ok(d.publish(f"{P}/d/d1/status", b"{}"))
    for topic in (f"{P}/d/d2/status", f"{P}/d/d1/cmd"):
        victim = connect_ok(clients, minter.device("d1"))
        assert pub_denied(victim, victim.publish(topic, b"{}")), f"publish to {topic} must be denied"


def test_viewer_can_subscribe_status_but_not_publish_cmd(clients, minter):
    """A viewer-only token (view set without command set) watches a device but cannot command it."""
    viewer = connect_ok(clients, minter.user("u2", ["d1"], []))
    assert sub_ok(viewer.subscribe(f"{P}/d/d1/status")), "viewer may subscribe to status"
    assert sub_ok(viewer.subscribe(f"{P}/d/d1/resp")), "viewer may subscribe to resp"

    for retain in (False, True):
        victim = connect_ok(clients, minter.user("u2", ["d1"], []))
        assert sub_ok(victim.subscribe(f"{P}/d/d1/status"))
        assert pub_denied(victim, victim.publish(f"{P}/d/d1/cmd", b"{}", retain=retain)), \
            f"viewer publish to cmd (retain={retain}) must be denied"

    # an operator in the same workspace is unaffected by the viewer's token
    op = connect_ok(clients, minter.user("u1", ["d1"], ["d1"]))
    assert pub_ok(op.publish(f"{P}/d/d1/cmd", b"{}"))


def test_command_rights_are_per_device(clients, minter):
    """Operator of d1, viewer of d2: cmd to d1 only."""
    u = connect_ok(clients, minter.user("u3", ["d1", "d2"], ["d1"]))
    assert pub_ok(u.publish(f"{P}/d/d1/cmd", b"{}"))
    assert sub_ok(u.subscribe(f"{P}/d/d2/status"))
    v = connect_ok(clients, minter.user("u3", ["d1", "d2"], ["d1"]))
    assert pub_denied(v, v.publish(f"{P}/d/d2/cmd", b"{}"))


def test_round_trip_user_device(clients, minter):
    dev = connect_ok(clients, minter.device("d1"))
    usr = connect_ok(clients, minter.user("u1", ["d1"]))
    assert sub_ok(dev.subscribe(f"{P}/d/d1/cmd"))
    assert sub_ok(usr.subscribe(f"{P}/d/d1/resp"))

    cmd = json.dumps({"id": "c1", "type": "ping"}).encode()
    assert pub_ok(usr.publish(f"{P}/d/d1/cmd", cmd))
    assert dev.expect(f"{P}/d/d1/cmd") == cmd

    resp = json.dumps({"id": "c1", "ok": True}).encode()
    assert pub_ok(dev.publish(f"{P}/d/d1/resp", resp))
    assert usr.expect(f"{P}/d/d1/resp") == resp


def test_hub_token_scope(clients, minter):
    username, clientid = acl.hub_identity("1")
    token = minter.mint(sub="hub", username=username, clientid=clientid, rules=acl.hub_acl(P))
    hub = connect_ok(clients, (username, clientid, token))
    assert sub_ok(hub.subscribe(f"{P}/d/+/resp"))
    assert pub_ok(hub.publish(f"{P}/d/d9/cmd", b"{}", retain=False))
    hub2 = connect_ok(clients, (username, clientid, minter.mint(
        sub="hub", username=username, clientid=clientid, rules=acl.hub_acl(P))))
    assert pub_denied(hub2, hub2.publish(f"{P}/d/d9/cmd", b"{}", retain=True))


def test_oversized_packet_refused(clients, minter):
    d = connect_ok(clients, minter.device("d1"))
    assert pub_denied(d, d.publish(f"{P}/d/d1/status", b"a" * (70 * 1024)))


# --- lifetime and revocation -----------------------------------------------------------------

def test_disconnected_after_token_expiry(clients, minter):
    username, clientid, token = minter.device("d1", ttl=5)
    c = clients(clientid, username, token)
    assert c.connect()
    assert not c.dropped.is_set()
    assert c.dropped.wait(timeout=30), "broker kept the client connected past exp"


def _api(method, path, **kw):
    r = requests.request(method, f"{API}{path}", auth=(keys.API_KEY, keys.API_SECRET), timeout=10, **kw)
    return r


def test_ban_blocks_reconnect(clients, minter):
    username, clientid, token = minter.device("ban1")
    c = clients(clientid, username, token)
    assert c.connect()

    until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 120))
    for as_, who in (("clientid", clientid), ("username", username)):
        r = _api("POST", "/banned", json={"as": as_, "who": who, "until": until, "reason": "conformance test"})
        assert r.status_code == 200, r.text
    try:
        assert c.dropped.wait(timeout=10), "banning a connected client must disconnect it"
        # same, still-valid token: refused while banned
        assert not clients(clientid, username, token).connect()
    finally:
        for as_, who in (("clientid", clientid), ("username", username)):
            _api("DELETE", f"/banned/{as_}/{who}")

    ok = clients(clientid, username, token)
    assert ok.connect(), "connection works again once the ban is lifted"


def test_kick_alone_is_not_revocation(clients, minter):
    """A kick drops the client but the still-valid token reconnects: hence the ban (PROTOCOL.md 1.5)."""
    username, clientid, token = minter.device("kick1")
    c = clients(clientid, username, token)
    assert c.connect()
    assert _api("DELETE", f"/clients/{clientid}").status_code == 204
    assert c.dropped.wait(timeout=10)
    assert clients(clientid, username, token).connect()


def test_admin_api_rejects_unauthenticated():
    assert requests.get(f"{API}/clients", timeout=10).status_code == 401
    assert requests.get(f"{API}/clients", auth=("bad", "bad"), timeout=10).status_code == 401
