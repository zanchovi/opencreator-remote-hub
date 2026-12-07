"""One-shot publish of a command to a device with the hub's MQTT identity (web process; PROTOCOL.md 2, 6.2).
Owned by the printers ticket; used by jobs."""
import json
import logging
import ssl
import threading
import time
import uuid

import paho.mqtt.client as mqtt
from django.conf import settings
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

from apps.printers import acl
from apps.printers.tokens import mint_hub_token

log = logging.getLogger(__name__)

CMD_EXPIRY_S = 60
CONNECT_TIMEOUT_S = 5
PUBLISH_TIMEOUT_S = 5
KEEPALIVE_S = 30
# PUBACK reason code: the broker accepted the message but nobody is subscribed to the topic. Agents connect with
# clean_start (PROTOCOL.md 2), so for a cmd topic this means the device is not connected.
NO_MATCHING_SUBSCRIBERS = 0x10


class BrokerUnavailable(Exception):
    pass


class DeviceOffline(BrokerUnavailable):
    """The broker took the command but the device is not connected, so nobody will ever receive it."""


def envelope(type_: str, data: dict, msg_id: str | None = None) -> dict:
    return {"v": 1, "id": msg_id or uuid.uuid4().hex, "ts": int(time.time() * 1000), "type": type_, "data": data}


def publish_cmd(device_id: str, type_: str, data: dict, msg_id: str | None = None) -> str:
    """Publish a cmd envelope {"v":1,"id","ts","type","data"} to P/d/<device_id>/cmd, QoS 1, retain False,
    MQTT5 message expiry 60 s. The envelope id is `msg_id` (uuid4 hex, chosen by the caller) or a new uuid4 hex.
    Returns the envelope id. Raises DeviceOffline when the broker reports no subscriber, BrokerUnavailable on any
    other delivery failure."""
    msg = envelope(type_, data, msg_id)
    payload = json.dumps(msg, separators=(",", ":"))
    topic = acl.t(settings.TOPIC_PREFIX, device_id, "cmd")
    connected = threading.Event()
    state = {"connect_rc": None, "publish_rc": None}

    def on_connect(client, userdata, flags, reason_code, properties):
        state["connect_rc"] = reason_code
        connected.set()

    def on_publish(client, userdata, mid, reason_code, properties):
        state["publish_rc"] = reason_code

    client = None
    try:
        token, _, _, username, clientid = mint_hub_token()
        client = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=clientid, protocol=mqtt.MQTTv5)
        client.username_pw_set(username, token)
        if settings.HUB_MQTT_TLS:
            client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        client.on_connect = on_connect
        client.on_publish = on_publish
        client.connect(settings.HUB_MQTT_HOST, settings.HUB_MQTT_PORT, keepalive=KEEPALIVE_S, clean_start=True)
        client.loop_start()
        if not connected.wait(CONNECT_TIMEOUT_S):
            raise BrokerUnavailable("connect timed out")
        rc = state["connect_rc"]
        if rc is None or getattr(rc, "is_failure", rc != 0):
            raise BrokerUnavailable(f"connect refused: {rc}")
        props = Properties(PacketTypes.PUBLISH)
        props.MessageExpiryInterval = CMD_EXPIRY_S
        info = client.publish(topic, payload, qos=1, retain=False, properties=props)
        info.wait_for_publish(PUBLISH_TIMEOUT_S)
        if not info.is_published():
            raise BrokerUnavailable("publish not acknowledged")
        rc = state["publish_rc"]
        if rc is not None and getattr(rc, "is_failure", False):
            raise BrokerUnavailable(f"publish refused: {rc}")
        if rc is not None and getattr(rc, "value", rc) == NO_MATCHING_SUBSCRIBERS:
            raise DeviceOffline("device not connected (no matching subscribers)")
    except BrokerUnavailable as e:
        log.warning("publishing %s to device %s failed: %s", type_, device_id, e)
        raise
    except Exception as e:  # noqa: BLE001 - socket, TLS, paho or key errors all mean "couldn't deliver"
        log.warning("publishing %s to device %s failed: %s", type_, device_id, type(e).__name__)
        raise BrokerUnavailable(type(e).__name__) from None
    finally:
        if client is not None:
            try:
                client.disconnect()
                client.loop_stop()
            except Exception:  # noqa: BLE001
                pass
    log.info("published %s to device %s", type_, device_id)
    return msg["id"]
