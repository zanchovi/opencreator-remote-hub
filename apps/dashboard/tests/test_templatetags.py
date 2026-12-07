import pytest

from apps.dashboard.templatetags.dashboard import connected_from, model_name


@pytest.mark.parametrize("raw, shown", [
    ("Creator5Pro", "Creator 5 Pro"), ("Creator5", "Creator 5"), ("SomethingElse", "SomethingElse"), ("", ""), (None, None),
])
def test_model_name(raw, shown):
    assert model_name(raw) == shown


@pytest.mark.parametrize("raw, shown", [
    ("127.0.0.1", "this network (127.0.0.1)"),
    ("192.168.1.20", "this network (192.168.1.20)"),
    ("10.0.0.5", "this network (10.0.0.5)"),
    ("172.20.1.1", "this network (172.20.1.1)"),
    ("169.254.3.4", "this network (169.254.3.4)"),
    ("::1", "this network (::1)"),
    ("fe80::1", "this network (fe80::1)"),
    ("fd00::5", "this network (fd00::5)"),
    ("203.0.113.7", "203.0.113.7"),   # documentation range: not "this network"
    ("8.8.8.8", "8.8.8.8"),
    ("not an ip", "not an ip"),
    ("", ""),
])
def test_connected_from(raw, shown):
    assert connected_from(raw) == shown
