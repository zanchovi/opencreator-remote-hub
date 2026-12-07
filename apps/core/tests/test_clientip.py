import pytest
from django.http import HttpResponse
from django.test import RequestFactory

from apps.core.clientip import resolve
from apps.core.ratelimit import client_ip

SECRET = "s" * 40
rf = RequestFactory()


def req(**meta):
    meta.setdefault("REMOTE_ADDR", "10.42.3.7")  # the proxy
    return rf.get("/", **meta)


@pytest.fixture
def proxy(settings):
    settings.CLIENT_IP_MODE = "proxy"
    settings.TRUSTED_PROXY_CIDRS = ["10.42.0.0/16", "127.0.0.0/8"]


@pytest.fixture
def cf(settings):
    settings.CLIENT_IP_MODE = "cloudflare"
    settings.CLOUDFLARE_ORIGIN_SECRET = SECRET
    settings.TRUSTED_PROXY_CIDRS = ["10.42.0.0/16"]


def test_proxy_skips_trusted_hops_from_right(proxy):
    r = req(HTTP_X_FORWARDED_FOR="6.6.6.6, 203.0.113.9, 10.42.0.15")
    assert resolve(r) == "203.0.113.9"
    assert client_ip(r) == "203.0.113.9"


def test_proxy_direct_client_cannot_spoof_xff(proxy):
    r = req(REMOTE_ADDR="198.51.100.4", HTTP_X_FORWARDED_FOR="1.2.3.4")
    assert resolve(r) == "198.51.100.4"


def test_proxy_trusted_peer_xff_honoured(proxy):
    assert resolve(req(REMOTE_ADDR="10.42.0.15", HTTP_X_FORWARDED_FOR="203.0.113.9")) == "203.0.113.9"


def test_proxy_no_xff_uses_remote_addr(proxy):
    assert resolve(req(REMOTE_ADDR="198.51.100.4")) == "198.51.100.4"


def test_proxy_all_trusted_falls_back_to_remote_addr(proxy):
    assert resolve(req(HTTP_X_FORWARDED_FOR="10.42.0.1, 10.42.0.2")) == "10.42.3.7"


def test_proxy_garbage_hop_does_not_guess(proxy):
    assert resolve(req(HTTP_X_FORWARDED_FOR="203.0.113.9, not-an-ip, 10.42.0.1")) == "10.42.3.7"


def test_proxy_ports_and_brackets(proxy):
    assert resolve(req(HTTP_X_FORWARDED_FOR="203.0.113.9:4431")) == "203.0.113.9"
    assert resolve(req(HTTP_X_FORWARDED_FOR="[2001:db8:1:2::5]:443")) == "2001:db8:1:2::"


def test_ipv6_collapses_to_64_and_stays_a_valid_ip(proxy):
    a = resolve(req(HTTP_X_FORWARDED_FOR="2001:db8:1:2:aaaa::1"))
    b = resolve(req(HTTP_X_FORWARDED_FOR="2001:db8:1:2:bbbb::9"))
    assert a == b == "2001:db8:1:2::"
    assert resolve(req(REMOTE_ADDR="::ffff:1.2.3.4")) == "1.2.3.4"


def test_tailnet_ipv6_not_collapsed(proxy):
    a = resolve(req(HTTP_X_FORWARDED_FOR="fd7a:115c:a1e0::1"))
    b = resolve(req(HTTP_X_FORWARDED_FOR="fd7a:115c:a1e0::2"))
    assert a != b


def test_direct_mode_ignores_headers(settings):
    settings.CLIENT_IP_MODE = "direct"
    r = req(REMOTE_ADDR="198.51.100.4", HTTP_X_FORWARDED_FOR="1.1.1.1", HTTP_CF_CONNECTING_IP="2.2.2.2")
    assert resolve(r) == "198.51.100.4"


def test_missing_everything_is_valid_ip(settings):
    settings.CLIENT_IP_MODE = "direct"
    r = rf.get("/")
    r.META.pop("REMOTE_ADDR", None)
    assert resolve(r) == "0.0.0.0"


def test_cf_without_secret_is_403(cf):
    from apps.core.middleware import CloudflareOriginMiddleware

    mw = CloudflareOriginMiddleware(lambda r: HttpResponse("ok"))
    assert mw(req(HTTP_CF_CONNECTING_IP="203.0.113.9")).status_code == 403
    assert mw(req(HTTP_X_ORIGIN_SECRET="wrong" * 10)).status_code == 403


def test_cf_healthz_exempt(cf):
    from apps.core.middleware import CloudflareOriginMiddleware

    r = rf.get("/healthz", REMOTE_ADDR="10.42.3.7")
    assert CloudflareOriginMiddleware(lambda r: HttpResponse("ok"))(r).status_code == 200


def test_cf_with_secret_serves_and_uses_cf_connecting_ip(cf):
    from apps.core.middleware import CloudflareOriginMiddleware

    seen = {}

    def view(request):
        seen["ip"] = resolve(request)
        seen["secret_left_in_meta"] = "HTTP_X_ORIGIN_SECRET" in request.META
        return HttpResponse("ok")

    r = req(
        HTTP_X_ORIGIN_SECRET=SECRET, HTTP_CF_CONNECTING_IP="203.0.113.77",
        HTTP_X_FORWARDED_FOR="6.6.6.6, 203.0.113.77, 10.42.0.9",
    )
    assert CloudflareOriginMiddleware(view)(r).status_code == 200
    assert seen == {"ip": "203.0.113.77", "secret_left_in_meta": False}


def test_cf_header_ignored_without_marker(cf):
    # A request that never passed the middleware must not trust CF-Connecting-IP.
    r = req(HTTP_CF_CONNECTING_IP="9.9.9.9", HTTP_X_FORWARDED_FOR="203.0.113.5, 10.42.0.9")
    assert resolve(r) == "203.0.113.5"


def test_settings_require_secret_in_cloudflare_mode():
    import subprocess
    import sys

    code = "import os;os.environ.update(DJANGO_SECRET_KEY='x'*50,CLIENT_IP_MODE='cloudflare',CLOUDFLARE_ORIGIN_SECRET='short');import config.settings"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode != 0 and "CLOUDFLARE_ORIGIN_SECRET" in out.stderr
