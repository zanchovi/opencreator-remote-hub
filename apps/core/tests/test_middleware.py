import pytest
from django.http import HttpResponse
from django.test import RequestFactory

from apps.core.middleware import (
    MAX_BODY,
    LargeBodyGuardMiddleware,
    RejectNulBytesMiddleware,
    SecurityHeadersMiddleware,
)

POLICY = "camera=(), microphone=(), geolocation=(), payment=()"
rf = RequestFactory()


def ok(request):
    return HttpResponse("view ran")


def test_permissions_policy_set():
    assert SecurityHeadersMiddleware(ok)(rf.get("/"))["Permissions-Policy"] == POLICY


def test_permissions_policy_does_not_overwrite_view_header():
    def view(request):
        resp = HttpResponse("x")
        resp["Permissions-Policy"] = "camera=(self)"
        return resp

    assert SecurityHeadersMiddleware(view)(rf.get("/"))["Permissions-Policy"] == "camera=(self)"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
def test_large_body_rejected(method):
    r = rf.generic(method, "/api/v1/x", b"", CONTENT_LENGTH=str(MAX_BODY + 1))
    resp = LargeBodyGuardMiddleware(ok)(r)
    assert resp.status_code == 413 and resp.content == b"Request too large."


def test_body_at_the_cap_and_gets_pass():
    assert LargeBodyGuardMiddleware(ok)(rf.generic("POST", "/x", b"", CONTENT_LENGTH=str(MAX_BODY))).content == b"view ran"
    assert LargeBodyGuardMiddleware(ok)(rf.get("/x", CONTENT_LENGTH=str(MAX_BODY * 9))).content == b"view ran"


def test_chunked_and_garbage_length_rejected():
    r = rf.generic("POST", "/x", b"", HTTP_TRANSFER_ENCODING="chunked")
    assert LargeBodyGuardMiddleware(ok)(r).status_code == 413
    r = rf.generic("POST", "/x", b"", CONTENT_LENGTH="abc")
    assert LargeBodyGuardMiddleware(ok)(r).status_code == 413


def test_blob_prefix_exempt_but_lookalikes_are_not():
    big = str(MAX_BODY * 100)
    assert LargeBodyGuardMiddleware(ok)(rf.generic("PUT", "/blob/abc", b"", CONTENT_LENGTH=big)).content == b"view ran"
    chunked = rf.generic("PUT", "/blob/abc", b"", HTTP_TRANSFER_ENCODING="chunked")
    assert LargeBodyGuardMiddleware(ok)(chunked).content == b"view ran"
    for path in ("/blobs/abc", "/x/blob/abc", "/blob"):
        assert LargeBodyGuardMiddleware(ok)(rf.generic("PUT", path, b"", CONTENT_LENGTH=big)).status_code == 413


def test_nul_bytes_rejected():
    mw = RejectNulBytesMiddleware(ok)
    assert mw(rf.get("/?q=%00")).status_code == 400
    assert mw(rf.get("/?q=a\x00b")).status_code == 400
    assert mw(rf.post("/", "code=AB%00CD", content_type="application/x-www-form-urlencoded")).status_code == 400


def test_nul_guard_ignores_clean_requests():
    mw = RejectNulBytesMiddleware(ok)
    assert mw(rf.get("/?q=ok")).content == b"view ran"
    assert mw(rf.post("/", "a=b", content_type="application/x-www-form-urlencoded")).content == b"view ran"
