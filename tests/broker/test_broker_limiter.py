"""EMQX conformance for the per-client publish limiter (deploy/emqx/emqx.conf: messages_rate = "20/s",
bytes_rate = "64KB/s" on the tcp and ws listeners).

Run through tests/broker/run.sh. Over the limit EMQX 5.8 does not disconnect the client: it stops reading from
its socket until the bucket refills, so a flood is spread out in time. The test publishes 200 QoS 1 messages as
fast as paho allows and checks how long the broker takes to acknowledge them, and that another client publishing
at the same time is not slowed down (the limit is per client, not per listener).
"""
import threading
import time

import pytest

from apps.printers import acl  # noqa: E402 (repo root is put on sys.path by conftest.py)
from tests.broker.test_broker_conformance import P, clients, connect_ok, minter, signing_key  # noqa: F401

pytestmark = pytest.mark.broker

RATE = 20          # messages per second per client
FLOOD = 200


def _flood(client, topic, n, payload=b"{}"):
    """Publish n QoS 1 messages back to back; return (seconds until all were acknowledged, acked count)."""
    acked = threading.Semaphore(0)
    client.c.on_publish = lambda c, u, mid, rc, p: acked.release()
    start = time.monotonic()
    for _ in range(n):
        client.c.publish(topic, payload, qos=1)
    done = 0
    deadline = start + 60
    while done < n and time.monotonic() < deadline and not client.dropped.is_set():
        if acked.acquire(timeout=0.5):
            done += 1
    return time.monotonic() - start, done


def test_flooding_client_is_throttled_not_disconnected(clients, minter):
    d = connect_ok(clients, minter.device("flood1"))
    elapsed, done = _flood(d, acl.t(P, "flood1", "status"), FLOOD)
    assert not d.dropped.is_set(), "EMQX 5.8 throttles an over-rate client; it should not drop it"
    assert done == FLOOD, "every message is eventually accepted, just slowly"
    # Unlimited, 200 tiny QoS 1 publishes on loopback take well under a second. At 20/s with at most one
    # second's worth of burst, they take at least (200 - 20) / 20 = 9 s.
    assert elapsed >= (FLOOD - RATE) / RATE * 0.8, f"200 messages acknowledged in {elapsed:.2f} s: not limited"


def test_limit_is_per_client(clients, minter):
    """A second client gets its own 20/s while the first one floods."""
    flooder = connect_ok(clients, minter.device("flood2"))
    quiet = connect_ok(clients, minter.device("quiet2"))
    result = {}
    t = threading.Thread(target=lambda: result.setdefault("flood", _flood(flooder, acl.t(P, "flood2", "status"),
                                                                          FLOOD)))
    t.start()
    time.sleep(1.0)                    # the flooder is now well over its limit
    elapsed, done = _flood(quiet, acl.t(P, "quiet2", "status"), 10)
    assert done == 10 and elapsed < 2.0, f"a quiet client took {elapsed:.2f} s for 10 messages"
    t.join(timeout=60)
    assert result["flood"][1] == FLOOD
