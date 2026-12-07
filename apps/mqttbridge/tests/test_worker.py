import json
import queue as queue_mod
import threading
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from apps.mqttbridge import worker as worker_mod
from apps.mqttbridge.worker import FairQueue, Worker

P = "ocr/v1"
pytestmark = pytest.mark.django_db


class FakeClient:
    def __init__(self, client_id):
        self.client_id = client_id
        self.calls = []
        self.subscribed = None

    def username_pw_set(self, u, p):
        self.calls.append(("auth", u))

    def connect(self, host, port, keepalive, clean_start):
        self.calls.append(("connect", host, port, clean_start))

    def loop_start(self):
        self.calls.append(("loop_start",))

    def loop_stop(self):
        self.calls.append(("loop_stop",))

    def disconnect(self):
        self.calls.append(("disconnect",))

    def subscribe(self, topics):
        self.subscribed = [(t, o.QoS) for t, o in topics]


class FakeHandler:
    prefix = P

    def __init__(self):
        self.seen, self.ticks = [], 0

    def handle(self, topic, payload, retained):
        self.seen.append((topic, payload, retained))

    def tick(self, now=None):
        self.ticks += 1


@pytest.fixture
def made():
    return []


@pytest.fixture
def w(made):
    def factory(cid):
        c = FakeClient(cid)
        made.append(c)
        return c
    return Worker(FakeHandler(), client_factory=factory,
                  mint=lambda: ("SECRET-TOKEN", None, 100, "hub", "hub-x-1"))


def test_connect_subscribe_and_enqueue(w, made, caplog):
    w.connect()
    c = made[0]
    assert ("connect", "emqx", 1883, True) in c.calls and ("loop_start",) in c.calls
    assert ("auth", "hub") in c.calls and w.refresh_at == pytest.approx(w.clock() + 80, abs=1)
    c.on_connect(c, None, {}, ReasonCode(PacketTypes.CONNACK, "Success"), None)
    assert c.subscribed == [(f"{P}/d/+/{leaf}", 1) for leaf in ("status", "conn", "event", "resp")]
    c.on_message(c, None, SimpleNamespace(topic=f"{P}/d/x/conn", payload=b"{}", retain=True))
    assert w.queue.qsize() == 1
    w.step(0)
    assert w.handler.seen == [(f"{P}/d/x/conn", b"{}", True)]
    assert w.handler.ticks == 1
    assert "SECRET-TOKEN" not in caplog.text


def test_failed_connack_marks_lost(w, made):
    w.connect()
    c = made[0]
    c.on_connect(c, None, {}, ReasonCode(PacketTypes.CONNACK, "Not authorized"), None)
    assert w._lost.is_set() and c.subscribed is None


def test_disconnect_marks_lost(w, made):
    w.connect()
    c = made[0]
    c.on_disconnect(c, None, None, ReasonCode(PacketTypes.DISCONNECT, "Unspecified error"), None)
    assert w._lost.is_set()


def test_queue_full_drops(w, made, monkeypatch):
    monkeypatch.setattr(w, "queue", FairQueue(1))
    w.connect()
    c = made[0]
    for _ in range(3):
        c.on_message(c, None, SimpleNamespace(topic="t", payload=b"", retain=False))
    assert w.queue.qsize() == 1 and w._dropped == 2


def _drain(q):
    out = []
    while True:
        try:
            out.append(q.get(timeout=0))
        except queue_mod.Empty:
            return out


def test_device_key():
    assert worker_mod.device_key(f"{P}/d/abc/status") == "abc"
    assert worker_mod.device_key("t") == ""


def test_fair_queue_round_robin_per_device_fifo():
    q = FairQueue(100)
    for i in range(5):
        q.put("a", ("a", i))
    q.put("b", ("b", 0))
    q.put("c", ("c", 0))
    q.put("b", ("b", 1))
    assert _drain(q) == [("a", 0), ("b", 0), ("c", 0), ("a", 1), ("b", 1), ("a", 2), ("a", 3), ("a", 4)]
    assert q.qsize() == 0 and not q._queues and not q._by_len and q._longest == 0


def test_fair_queue_full_drops_from_the_busiest_device():
    q = FairQueue(10)
    for i in range(8):
        assert q.put("flood", ("flood", i)) is None
    assert q.put("x", ("x", 0)) is None and q.put("y", ("y", 0)) is None
    assert q.put("z", ("z", 0)) == "flood"                   # full: the flood loses its newest, z gets in
    assert q.put("x", ("x", 1)) == "flood"
    assert q.put("flood", ("flood", 99)) == "flood"           # the busiest device's own message is the one dropped
    assert q.qsize() == 10
    got = _drain(q)
    assert [m for m in got if m[0] == "flood"] == [("flood", i) for i in range(6)]
    assert {m for m in got if m[0] != "flood"} == {("x", 0), ("x", 1), ("y", 0), ("z", 0)}


def test_fair_queue_tie_drops_incoming_and_others_still_fit():
    q = FairQueue(4)
    q.put("a", 1)
    q.put("a", 2)
    q.put("b", 1)
    q.put("b", 2)
    assert q.put("a", 3) == "a"                              # a ties for the longest: its new message goes
    assert q.put("c", 1) in ("a", "b")                       # c had nothing queued: one of the longest pays
    assert q.qsize() == 4 and 1 in _drain(q)


def test_fair_queue_longest_tracking_survives_churn():
    import random
    rnd = random.Random(7)
    q = FairQueue(50)
    shadow = {}
    for _ in range(5000):
        if rnd.random() < 0.6:
            key = rnd.choice("abcdefgh")
            dropped = q.put(key, key)
            if dropped is not None:
                assert shadow[dropped] == max(shadow.values())   # always the (or a) busiest device
                if dropped == key:
                    continue                                     # the incoming message was the one dropped
                shadow[dropped] -= 1
            shadow[key] = shadow.get(key, 0) + 1
        elif q.qsize():
            shadow[q.get(timeout=0)] -= 1
        shadow = {k: v for k, v in shadow.items() if v}
        assert q.qsize() == sum(shadow.values()) <= 50
        assert q._longest == max(shadow.values(), default=0)


def test_fair_queue_get_waits_for_put():
    q = FairQueue(10)
    with pytest.raises(queue_mod.Empty):
        q.get(timeout=0)
    t = threading.Timer(0.05, lambda: q.put("a", "late"))
    t.start()
    assert q.get(timeout=5) == "late"
    t.join()


def test_fair_queue_concurrent_put_and_get():
    q = FairQueue(64)
    got, dropped = [], []

    def producer(key):
        for i in range(2000):
            if q.put(key, (key, i)) is not None:
                dropped.append(key)
    threads = [threading.Thread(target=producer, args=(k,)) for k in "abc"]
    for t in threads:
        t.start()
    while any(t.is_alive() for t in threads) or q.qsize():
        try:
            got.append(q.get(timeout=0.01))
        except queue_mod.Empty:
            pass
    for t in threads:
        t.join()
    assert len(got) + len(dropped) == 6000
    for k in "abc":                                         # per-device order survives
        seq = [i for key, i in got if key == k]
        assert seq == sorted(seq)


def test_flooding_device_does_not_crowd_out_others(w, made):
    w.connect()
    c = made[0]
    w.queue = FairQueue(100)
    for i in range(1000):
        c.on_message(c, None, SimpleNamespace(topic=f"{P}/d/flood/event", payload=b"%d" % i, retain=False))
        if i % 100 == 0:
            c.on_message(c, None, SimpleNamespace(topic=f"{P}/d/quiet/event", payload=b"q", retain=False))
    assert w._dropped == 910
    w.step(0)
    w.step(0)
    assert [t for t, _, _ in w.handler.seen] == [f"{P}/d/flood/event", f"{P}/d/quiet/event"]
    while w.queue.qsize():
        w.step(0)
    assert sum(1 for t, _, _ in w.handler.seen if "quiet" in t) == 10


def test_periodic_tasks(w, monkeypatch):
    calls = []
    monkeypatch.setattr(worker_mod, "_retry_pending", lambda: calls.append("retry"))
    monkeypatch.setattr(worker_mod, "_purge_expired", lambda: calls.append("claims"))
    monkeypatch.setattr(worker_mod, "_purge_pending", lambda: calls.append("files"))
    now = w.clock()
    w.clock = lambda: now + 11
    w.step(0)
    assert calls == ["retry"]
    w.clock = lambda: now + 601
    w.step(0)
    assert calls == ["retry", "retry", "claims", "files"]


def test_periodic_failure_does_not_stop_loop(w, monkeypatch):
    def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(worker_mod, "_retry_pending", boom)
    now = w.clock()
    w.clock = lambda: now + 11
    w.step(0)


def test_run_reconnects_with_backoff_and_stops(w, made, monkeypatch):
    waits = []
    attempts = {"n": 0}

    def mint():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise OSError("down")
        return ("t", None, 100, "hub", "hub-x")
    w.mint = mint
    real_wait = w.stop_event.wait

    def wait(t):
        waits.append(t)
        return real_wait(0)
    monkeypatch.setattr(w.stop_event, "wait", wait)
    monkeypatch.setattr(w, "step", lambda timeout=0: w.stop())
    w.run()
    assert waits == [1.0, 2.0] and len(made) == 1
    assert ("disconnect",) in made[0].calls and ("loop_stop",) in made[0].calls


def test_command_help_and_run(monkeypatch):
    ran = []
    monkeypatch.setattr(Worker, "run", lambda self: ran.append(self))
    monkeypatch.setattr("signal.signal", lambda *a: None)
    call_command("mqtt_worker")
    assert len(ran) == 1
