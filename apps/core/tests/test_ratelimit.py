import pytest
from django.test import RequestFactory

from apps.core.ratelimit import client_ip, hash_value, hit


@pytest.mark.django_db
def test_hit_limits():
    assert all(hit("t:a", 3, 60) for _ in range(3))
    assert hit("t:a", 3, 60) is False
    assert hit("t:b", 3, 60) is True


def test_hash_value_stable_and_normalized():
    assert hash_value("A@b.com ") == hash_value("a@b.com")
    assert len(hash_value("x")) == 64


@pytest.mark.django_db
def test_window_not_extended_by_hits(monkeypatch):
    """Regression: DatabaseCache.incr reset expiry on each hit; the DB counter
    must keep counting across the whole window and reset in the next one."""
    import apps.core.ratelimit as rl

    t = [3600 * 1000 + 10]
    monkeypatch.setattr(rl.time, "time", lambda: t[0])
    for _ in range(10):
        assert hit("t:win", 10, 3600)
    t[0] += 3000  # 50 minutes later, same window
    assert hit("t:win", 10, 3600) is False
    t[0] += 700  # next window
    assert hit("t:win", 10, 3600) is True


