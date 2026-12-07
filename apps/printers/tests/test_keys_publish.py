"""MQTT signing keys (PROTOCOL.md 1.1), the rotate command, and publish_cmd with a fake paho client."""
import base64
import json
import os
import stat
from io import StringIO

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from django.core.management import call_command
from paho.mqtt.reasoncodes import ReasonCode
from paho.mqtt.packettypes import PacketTypes

from apps.printers import publish
from apps.printers.keys import KeyStore, get_keystore
from apps.printers.publish import BrokerUnavailable, publish_cmd

MAX_TTL = 3600


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def ks(tmp_path, clock):
    k = KeyStore(tmp_path / "data", MAX_TTL, clock=clock)
    k.ensure()
    return k


def state(ks):
    with open(os.path.join(ks.dir, "state.json")) as f:
        return json.load(f)


def test_layout_and_modes(ks):
    assert mode(ks.data_dir) == 0o700 and mode(ks.root) == 0o700 and mode(ks.dir) == 0o700
    assert os.listdir(ks.root) == ["mqtt"]
    st = state(ks)
    kid = st["active"]
    assert len(kid) == 16 and st["keys"][kid]["activate_after"] == st["keys"][kid]["created_at"]
    assert mode(os.path.join(ks.dir, f"{kid}.pem")) == 0o600 and mode(os.path.join(ks.dir, "state.json")) == 0o600


def test_ensure_idempotent(ks):
    before = state(ks)
    ks.ensure()
    assert state(ks) == before


def test_jwks_matches_signing_key(ks):
    (jwk,) = ks.jwks()["keys"]
    assert jwk["kid"] == ks.signing_key().kid
    priv = serialization.load_pem_private_key(ks.signing_key().private_pem, None)
    nums = priv.public_key().public_numbers()
    x = int.from_bytes(base64.urlsafe_b64decode(jwk["x"] + "=="), "big")
    y = int.from_bytes(base64.urlsafe_b64decode(jwk["y"] + "=="), "big")
    assert (x, y) == (nums.x, nums.y) and "=" not in jwk["x"] + jwk["y"]


def test_rotation_activation_and_pruning(ks, clock):
    old = ks.signing_key().kid
    new, activate_after = ks.rotate()
    assert activate_after == int(clock.t) + 600
    assert {k["kid"] for k in ks.jwks()["keys"]} == {old, new}     # published at once
    clock.t += 599
    assert ks.signing_key().kid == old                              # not signing yet
    clock.t += 1
    assert ks.signing_key().kid == new
    retired_at = clock.t
    assert state(ks)["keys"][old]["retired_at"] == int(retired_at)
    clock.t = retired_at + MAX_TTL + 599
    assert {k["kid"] for k in ks.jwks()["keys"]} == {old, new}     # still published for max TTL + grace
    clock.t = retired_at + MAX_TTL + 600
    assert {k["kid"] for k in ks.jwks()["keys"]} == {new}
    assert not os.path.exists(os.path.join(ks.dir, f"{old}.pem"))


def test_rotation_by_another_process_is_picked_up(ks, clock):
    other = KeyStore(ks.data_dir, MAX_TTL, clock=clock)            # e.g. manage.py rotate_mqtt_keys
    old = ks.signing_key().kid
    new, _ = other.rotate()
    assert set(ks.public_keys()) == {old, new}
    clock.t += 600
    assert ks.signing_key().kid == new


def test_double_rotation_activates_newest(ks, clock):
    k1, _ = ks.rotate()
    clock.t += 100
    k2, _ = ks.rotate()
    clock.t += 500
    assert ks.signing_key().kid == k1
    clock.t += 100
    assert ks.signing_key().kid == k2


def test_rotate_command(settings, tmp_path):
    settings.DATA_DIR = tmp_path / "cmd"
    before = get_keystore().signing_key().kid
    out = StringIO()
    call_command("rotate_mqtt_keys", stdout=out)
    assert "published now" in out.getvalue()
    kids = {k["kid"] for k in get_keystore().jwks()["keys"]}
    assert before in kids and len(kids) == 2
    assert get_keystore().signing_key().kid == before


# --- publish_cmd -------------------------------------------------------------------------------------


class FakeInfo:
    def __init__(self, published=True):
        self.published = published
        self.waited = None

    def wait_for_publish(self, timeout):
        self.waited = timeout

    def is_published(self):
        return self.published


class FakeClient:
    instances: list = []
    connack = 0
    puback = 0
    published = True
    connect_error = None

    def __init__(self, api, client_id, protocol):
        self.api, self.client_id, self.protocol = api, client_id, protocol
        self.sent = []
        self.events = []
        type(self).instances.append(self)

    def username_pw_set(self, username, password):
        self.username, self.password = username, password

    def tls_set(self, **kw):
        self.events.append("tls")

    def connect(self, host, port, keepalive, clean_start):
        if self.connect_error:
            raise self.connect_error
        self.events.append(("connect", host, port, clean_start))

    def loop_start(self):
        self.on_connect(self, None, None, ReasonCode(PacketTypes.CONNACK, identifier=self.connack), None)

    def publish(self, topic, payload, qos, retain, properties):
        self.sent.append((topic, json.loads(payload), qos, retain, properties))
        self.info = FakeInfo(self.published)
        if self.published:
            self.on_publish(self, None, 1, ReasonCode(PacketTypes.PUBACK, identifier=self.puback), None)
        return self.info

    def disconnect(self):
        self.events.append("disconnect")

    def loop_stop(self):
        self.events.append("loop_stop")


@pytest.fixture
def fake_paho(monkeypatch):
    class C(FakeClient):
        instances = []
    monkeypatch.setattr(publish.mqtt, "Client", C)
    return C


def test_publish_cmd(fake_paho, settings):
    device_id = "0" * 26
    env_id = publish_cmd(device_id, "job.download", {"url": "https://x"})
    (c,) = fake_paho.instances
    from paho.mqtt.enums import CallbackAPIVersion
    import paho.mqtt.client as mqtt
    assert c.api == CallbackAPIVersion.VERSION2 and c.protocol == mqtt.MQTTv5
    assert c.events[0] == ("connect", settings.HUB_MQTT_HOST, settings.HUB_MQTT_PORT, True)
    assert c.username == "hub" and c.client_id.startswith("hub-")
    claims = jwt.decode(c.password, options={"verify_signature": False})
    assert claims["sub"] == "hub" and claims["clientid"] == c.client_id
    topic, msg, qos, retain, props = c.sent[0]
    assert topic == f"ocr/v1/d/{device_id}/cmd" and qos == 1 and retain is False
    assert props.MessageExpiryInterval == 60
    assert set(msg) == {"v", "id", "ts", "type", "data"}
    assert msg["v"] == 1 and msg["id"] == env_id and len(env_id) == 32 and msg["type"] == "job.download"
    assert msg["data"] == {"url": "https://x"} and msg["ts"] > 1_700_000_000_000
    assert c.info.waited == 5
    assert c.events[-2:] == ["disconnect", "loop_stop"]
    assert "tls" not in c.events


def test_publish_cmd_tls(fake_paho, settings):
    settings.HUB_MQTT_TLS = True
    publish_cmd("0" * 26, "ping", {})
    assert "tls" in fake_paho.instances[0].events


@pytest.mark.parametrize("attr,value", [
    ("connect_error", ConnectionRefusedError("nope")),
    ("connack", 135),          # not authorized
    ("published", False),      # no PUBACK in time
    ("puback", 135),           # publish refused
])
def test_publish_cmd_failures(fake_paho, attr, value):
    setattr(fake_paho, attr, value)
    with pytest.raises(BrokerUnavailable):
        publish_cmd("0" * 26, "ping", {})
    c = fake_paho.instances[0]
    assert "disconnect" in c.events                                # always cleaned up


def test_publish_cmd_connack_timeout(fake_paho, monkeypatch):
    monkeypatch.setattr(fake_paho, "loop_start", lambda self: None)
    monkeypatch.setattr(publish, "CONNECT_TIMEOUT_S", 0.01)
    with pytest.raises(BrokerUnavailable):
        publish_cmd("0" * 26, "ping", {})


def test_publish_cmd_uses_callers_msg_id(fake_paho):
    assert publish_cmd("0" * 26, "job.download", {}, msg_id="ab" * 16) == "ab" * 16
    assert fake_paho.instances[0].sent[0][1]["id"] == "ab" * 16


def test_publish_cmd_no_matching_subscribers_is_device_offline(fake_paho):
    """PUBACK 0x10: the broker took it but the device (clean_start) isn't connected, so nobody ever will."""
    fake_paho.puback = 0x10
    with pytest.raises(publish.DeviceOffline):
        publish_cmd("0" * 26, "ping", {})
    assert issubclass(publish.DeviceOffline, BrokerUnavailable)
    assert "disconnect" in fake_paho.instances[0].events
