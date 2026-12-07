"""BrokerAdmin and publish_cmd against the real EMQX test stack (tests/broker). Skipped unless OCR_BROKER_TEST=1.

Start the stack first (tests/broker/run.sh does keys.py + `docker compose up`); tokens here are signed with the
harness key the stack's JWKS publishes, not the app's KeyStore."""
import importlib.util
import json
import os
import secrets
import threading
import time
from pathlib import Path

import jwt
import paho.mqtt.client as mqtt
import pytest
import requests
from paho.mqtt.enums import CallbackAPIVersion

from apps.core.ids import new_id
from apps.printers import acl, publish
from apps.printers.broker_admin import BrokerAdmin

pytestmark = pytest.mark.skipif(os.environ.get("OCR_BROKER_TEST") != "1",
                                reason="needs OCR_BROKER_TEST=1 and the tests/broker EMQX stack")

HOST, PORT, API = "127.0.0.1", 21883, "http://127.0.0.1:21808"
ISS = "https://hub.test"
P = "ocr/v1"


def _harness():
    path = Path(__file__).resolve().parents[3] / "tests" / "broker" / "keys.py"
    spec = importlib.util.spec_from_file_location("broker_harness_keys", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sign(sub, username, clientid, rules, ttl=300):
    h = _harness()
    now = int(time.time())
    payload = {"iss": ISS, "aud": "ocr-mqtt", "sub": sub, "iat": now, "exp": now + ttl, "jti": secrets.token_hex(8),
               "clientid": clientid, "username": username, "acl": rules}
    pem = h.load_key()
    return jwt.encode(payload, pem, algorithm="ES256", headers={"kid": h.KID}), now + ttl, ttl, username, clientid


def admin():
    h = _harness()
    return BrokerAdmin(API, h.API_KEY, h.API_SECRET)


class Conn:
    def __init__(self, username, clientid, token):
        self.connected, self.disconnected = threading.Event(), threading.Event()
        self.rc = None
        self.messages = []
        self.c = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=clientid, protocol=mqtt.MQTTv5)
        self.c.username_pw_set(username, token)
        self.c.on_connect = self._on_connect
        self.c.on_disconnect = lambda *a: self.disconnected.set()
        self.c.on_message = lambda c, u, m: self.messages.append(m)
        self.c.connect(HOST, PORT, clean_start=True)
        self.c.loop_start()

    def _on_connect(self, client, userdata, flags, rc, props):
        self.rc = rc
        self.connected.set()

    def close(self):
        self.c.disconnect()
        self.c.loop_stop()


def unban(as_, who):
    h = _harness()
    requests.delete(f"{API}/api/v5/banned/{as_}/{who}", auth=(h.API_KEY, h.API_SECRET), timeout=5)


def test_ban_and_kick_device():
    device_id = new_id()
    username, clientid = acl.device_identity(device_id)
    token = sign(f"device:{device_id}", username, clientid, acl.device_acl(P, device_id))[0]
    conn = Conn(username, clientid, token)
    try:
        assert conn.connected.wait(5) and not conn.rc.is_failure
        b = admin()
        assert b.ban("clientid", clientid, 60, "live test") is True
        assert b.ban("clientid", clientid, 60, "live test") is True          # already exists is fine
        b.kick(clientid)
        assert conn.disconnected.wait(5)
        conn.close()
        again = Conn(username, clientid, token)                               # banned: refused
        try:
            assert again.connected.wait(5) is False or again.rc.is_failure
        finally:
            again.close()
    finally:
        unban("clientid", clientid)
        conn.close()


def test_kick_username():
    uid = new_id()
    username, clientid = acl.user_identity(uid, 1)
    token = sign(f"user:{uid}", username, clientid, [])[0]
    conn = Conn(username, clientid, token)
    try:
        assert conn.connected.wait(5) and not conn.rc.is_failure
        admin().kick_username(username)
        assert conn.disconnected.wait(5)
    finally:
        conn.close()


def test_publish_cmd_live(monkeypatch, settings):
    settings.HUB_MQTT_HOST, settings.HUB_MQTT_PORT, settings.HUB_MQTT_TLS = HOST, PORT, False
    monkeypatch.setattr(publish, "mint_hub_token",
                        lambda: sign("hub", *acl.hub_identity("live"), acl.hub_acl(P)))
    device_id = new_id()
    username, clientid = acl.device_identity(device_id)
    dev = Conn(username, clientid, sign(f"device:{device_id}", username, clientid, acl.device_acl(P, device_id))[0])
    try:
        assert dev.connected.wait(5) and not dev.rc.is_failure
        subscribed = threading.Event()
        dev.c.on_subscribe = lambda *a: subscribed.set()
        dev.c.subscribe(acl.t(P, device_id, "cmd"), qos=1)
        assert subscribed.wait(5)
        env_id = publish.publish_cmd(device_id, "ping", {})
        deadline = time.time() + 5
        while not dev.messages and time.time() < deadline:
            time.sleep(0.05)
        (m,) = dev.messages
        assert json.loads(m.payload)["id"] == env_id and m.retain is False
        assert getattr(m.properties, "MessageExpiryInterval", None) in (59, 60)
    finally:
        dev.close()
