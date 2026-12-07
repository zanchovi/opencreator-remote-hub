"""The MQTT connection loop behind `manage.py mqtt_worker`. paho's network thread only enqueues messages; this
thread (the caller of run()) does every ORM write."""
import logging
import queue
import ssl
import threading
import time
from collections import OrderedDict, deque

import paho.mqtt.client as mqtt
from django.conf import settings
from django.db import close_old_connections
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.subscribeoptions import SubscribeOptions

from .handlers import Handler

log = logging.getLogger(__name__)

LEAVES = ("status", "conn", "event", "resp")
BACKOFF_MIN_S, BACKOFF_MAX_S = 1.0, 30.0
TOKEN_REFRESH_FRACTION = 0.8
QUEUE_MAX = 10000
LOOP_TIMEOUT_S = 0.25
DB_CLOSE_EVERY_S = 30.0


def _mint():
    from apps.printers.tokens import mint_hub_token
    return mint_hub_token()


def _retry_pending():
    from apps.printers.broker_admin import retry_pending
    retry_pending()


def _purge_expired():
    from apps.printers.claims import purge_expired
    purge_expired()


def _purge_pending():
    from apps.files.services import purge_pending
    purge_pending()


class FairQueue:
    """Bounded queue with one FIFO per device, served round-robin, so a flooding device only delays itself. When
    full, the device with the most queued messages loses its newest one (the incoming message, if that is the
    device). put() runs on paho's network thread and get() on the worker thread; one lock guards all state.
    Finding the largest device is O(1): devices are indexed by their queue length."""

    def __init__(self, maxsize: int):
        self.maxsize = maxsize
        self._cond = threading.Condition()
        self._queues: OrderedDict[str, deque] = OrderedDict()   # serving order
        self._by_len: dict[int, set[str]] = {}                  # queue length -> devices
        self._longest = 0
        self._size = 0

    def put(self, key: str, item) -> str | None:
        """Enqueue `item` for device `key`. Returns the key of the device that lost a message, or None."""
        with self._cond:
            dropped = None
            if self._size >= self.maxsize:
                q = self._queues.get(key)
                if q is None or len(q) < self._longest:
                    dropped = next(iter(self._by_len[self._longest]))
                    self._queues[dropped].pop()
                    self._resized(dropped, -1)
                else:
                    return key
            q = self._queues.get(key)
            if q is None:
                q = self._queues[key] = deque()
            q.append(item)
            self._resized(key, +1)
            self._cond.notify()
            return dropped

    def get(self, timeout: float | None = None):
        """The next item, round-robin over devices. Raises queue.Empty after `timeout` seconds."""
        with self._cond:
            if not self._cond.wait_for(lambda: self._size > 0, timeout):
                raise queue.Empty
            key, q = next(iter(self._queues.items()))
            item = q.popleft()
            self._resized(key, -1)
            if q:
                self._queues.move_to_end(key)
            return item

    def qsize(self) -> int:
        with self._cond:
            return self._size

    def _resized(self, key: str, delta: int) -> None:
        """Bookkeeping after the device's queue grew or shrank by one. Caller holds the lock."""
        new = len(self._queues[key])
        old = new - delta
        self._size += delta
        if old:
            peers = self._by_len[old]
            peers.discard(key)
            if not peers:
                del self._by_len[old]
                if old == self._longest:
                    self._longest = new     # lengths move by one, so this key is now among the longest
        if new:
            self._by_len.setdefault(new, set()).add(key)
            self._longest = max(self._longest, new)
        else:
            del self._queues[key]


def device_key(topic: str) -> str:
    """The device segment of P/d/<device>/<leaf>: the unit of fairness. Topics are not validated here."""
    parts = topic.rsplit("/", 2)
    return parts[1] if len(parts) == 3 else ""


def default_client_factory(client_id: str):
    return mqtt.Client(CallbackAPIVersion.VERSION2, client_id=client_id, protocol=mqtt.MQTTv5)


class Worker:
    # (name, interval seconds, callable); the callables are looked up at call time so tests can swap them.
    def __init__(self, handler: Handler | None = None, client_factory=default_client_factory, mint=None,
                 clock=time.monotonic):
        self.handler = handler or Handler()
        self.client_factory = client_factory
        self.mint = mint or _mint
        self.clock = clock
        self.queue = FairQueue(QUEUE_MAX)
        self.stop_event = threading.Event()
        self.client = None
        self.refresh_at = 0.0
        self._connected = threading.Event()   # set by on_connect, cleared by on_disconnect
        self._lost = threading.Event()
        self._timers = {"retry": (10.0, lambda: _retry_pending()),
                        "purge": (600.0, self._purge_all),
                        "db": (DB_CLOSE_EVERY_S, close_old_connections)}
        self._next = {k: self.clock() + v[0] for k, v in self._timers.items()}
        self._dropped = 0

    @staticmethod
    def _purge_all():
        _purge_expired()
        _purge_pending()

    def stop(self) -> None:
        self.stop_event.set()

    # --- paho callbacks (network thread: no ORM here) ---------------------------------------------------

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if getattr(reason_code, "is_failure", False):
            log.warning("hub MQTT connect refused: %s", reason_code)
            self._lost.set()
            return
        prefix = self.handler.prefix
        client.subscribe([(f"{prefix}/d/+/{leaf}", SubscribeOptions(qos=1)) for leaf in LEAVES])
        self._connected.set()
        log.info("hub MQTT connected")

    def _on_disconnect(self, client, userdata, flags, reason_code=None, properties=None):
        log.info("hub MQTT disconnected (%s)", reason_code)
        self._connected.clear()
        self._lost.set()

    def _on_message(self, client, userdata, msg):
        topic = msg.topic
        dropped = self.queue.put(device_key(topic), (topic, bytes(msg.payload), bool(msg.retain)))
        if dropped is not None:
            self._dropped += 1   # only this thread writes it
            if self._dropped % 100 == 1:
                log.warning("hub MQTT queue full; dropped %d message(s), latest from the busiest device %r",
                            self._dropped, dropped[:64])

    # --- connection ---------------------------------------------------------------------------------------

    def connect(self) -> None:
        """Mint a token and start a client. Raises on failure (caller backs off)."""
        token, _expires_at, expires_in, username, client_id = self.mint()
        client = self.client_factory(client_id)
        client.username_pw_set(username, token)
        if settings.HUB_MQTT_TLS:
            client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        client.on_connect, client.on_disconnect, client.on_message = (
            self._on_connect, self._on_disconnect, self._on_message)
        self._lost.clear()
        self._connected.clear()
        client.connect(settings.HUB_MQTT_HOST, settings.HUB_MQTT_PORT, keepalive=30, clean_start=True)
        client.loop_start()
        self.client = client
        ttl = expires_in if isinstance(expires_in, (int, float)) and expires_in > 0 else settings.HUB_MQTT_TTL_S
        self.refresh_at = self.clock() + ttl * TOKEN_REFRESH_FRACTION

    def close(self) -> None:
        client, self.client = self.client, None
        if client is None:
            return
        try:
            client.disconnect()
            client.loop_stop()
        except Exception:
            log.debug("hub MQTT close failed", exc_info=True)
        self._connected.clear()

    # --- loop ---------------------------------------------------------------------------------------------

    def step(self, timeout: float = LOOP_TIMEOUT_S) -> None:
        """One iteration: handle one queued message (or wait up to `timeout`), then run due timers."""
        try:
            topic, payload, retained = self.queue.get(timeout=timeout)
            self.handler.handle(topic, payload, retained)
        except queue.Empty:
            pass
        self.handler.tick()
        now = self.clock()
        for name, (interval, fn) in self._timers.items():
            if now >= self._next[name]:
                self._next[name] = now + interval
                try:
                    fn()
                except Exception:
                    log.exception("mqtt_worker: periodic task %s failed", name)
                    close_old_connections()

    def run(self) -> None:
        backoff = BACKOFF_MIN_S
        while not self.stop_event.is_set():
            try:
                self.connect()
            except Exception as e:
                log.warning("hub MQTT connect failed (%s); retrying in %.0f s", type(e).__name__, backoff)
                self.close()
                if self.stop_event.wait(backoff):
                    break
                backoff = min(backoff * 2, BACKOFF_MAX_S)
                continue
            while not self.stop_event.is_set() and not self._lost.is_set() and self.clock() < self.refresh_at:
                if self._connected.is_set():
                    backoff = BACKOFF_MIN_S
                self.step()
            refresh = not self._lost.is_set() and not self.stop_event.is_set()
            self.close()
            if refresh:
                log.info("hub MQTT token refresh: reconnecting")
                continue
            if not self.stop_event.is_set():
                if self.stop_event.wait(backoff):
                    break
                backoff = min(backoff * 2, BACKOFF_MAX_S)
        self.close()
