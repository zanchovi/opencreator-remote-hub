"""/blob/<key>?exp=&sig= for the local backend (PROTOCOL.md 6.2): signatures, expiry, traversal, size caps."""
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from apps.files.models import File
from apps.files.storage import get_storage, storage_key
from apps.files.tests.fixtures import BODY

pytestmark = pytest.mark.django_db


def rel(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}"


def qs(url):
    q = parse_qs(urlsplit(url).query)
    return q["exp"][0], q["sig"][0]


def assert_404(r):
    assert r.status_code == 404
    assert r.json() == {"error": {"code": "not_found", "message": "not found"}}


@pytest.fixture
def ws(make_workspace):
    return make_workspace()


@pytest.fixture
def pending(ws, make_file):
    return make_file(ws, status=File.Status.PENDING, upload=False)


def put_url(f, ttl=600):
    return get_storage().presign_put(f.storage_key, f.size, ttl).url


def test_get(ws, make_file, client):
    f = make_file(ws)
    r = client.get(rel(get_storage().presign_get(f.storage_key, 60).url))
    assert r.status_code == 200 and b"".join(r.streaming_content) == BODY
    assert r["Content-Type"] == "application/octet-stream"
    assert r["X-Content-Type-Options"] == "nosniff"
    assert r["Content-Disposition"].startswith("attachment")
    assert r["Cache-Control"] == "no-store"
    assert "sandbox" in r["Content-Security-Policy"]


def test_get_tamper_and_expiry(ws, make_file, client):
    f = make_file(ws)
    url = get_storage().presign_get(f.storage_key, 60).url
    path = urlsplit(url).path
    exp, sig = qs(url)
    tampered = ("0" if sig[0] != "0" else "1") + sig[1:]
    assert_404(client.get(f"{path}?exp={exp}&sig={tampered}"))
    assert_404(client.get(f"{path}?exp={int(exp) + 1}&sig={sig}"))
    assert_404(client.get(f"{path}?exp={exp}"))
    assert_404(client.get(path))
    # A PUT signature does not authorize a GET, nor a GET signature a PUT.
    assert_404(client.get(rel(get_storage().presign_put(f.storage_key, f.size, 60).url)))
    expired = get_storage().presign_get(f.storage_key, -5).url
    assert_404(client.get(rel(expired)))


def test_signature_bound_to_key(ws, make_workspace, make_file, client):
    """A signature for one workspace's object can't be pointed at another's."""
    mine = make_file(ws, filename="mine.gcode")
    theirs = make_file(make_workspace("Other"), filename="theirs.gcode")
    my_url = get_storage().presign_get(mine.storage_key, 60).url
    their_path = "/blob/" + quote(theirs.storage_key)
    assert_404(client.get(f"{their_path}?{urlsplit(my_url).query}"))
    my_put = get_storage().presign_put(mine.storage_key, mine.size, 60).url
    assert_404(client.put(f"{their_path}?{urlsplit(my_put).query}", data=BODY,
                          content_type="application/octet-stream"))


@pytest.mark.parametrize("key", ["w/../../etc/passwd", "w/x/y/../../../data/blob_hmac.key", "blob_hmac.key",
                                 "w/{ws}/{fid}/a/b.gcode", "w/{ws}/{fid}/..", "u/{ws}/{fid}/a.gcode"])
def test_traversal_even_when_signed(ws, client, key):
    """A validly signed but malformed key never reaches the filesystem."""
    storage = get_storage()
    key = key.format(ws=ws.id, fid="01j0000000000000000000000b")
    url = storage.sign_url("GET", key, 60).url       # bypasses presign_get's own key check
    assert_404(client.get(rel(url)))
    url = storage.sign_url("PUT", key, 60).url
    assert_404(client.put(rel(url), data=b"x", content_type="application/octet-stream"))


def test_get_missing_object(ws, pending, client):
    assert_404(client.get(rel(get_storage().presign_get(pending.storage_key, 60).url)))


def test_put(ws, pending, client):
    r = client.put(rel(put_url(pending)), data=BODY, content_type="application/octet-stream")
    assert r.status_code == 200
    assert get_storage().path_for(pending.storage_key).read_bytes() == BODY


def test_put_needs_pending_row(ws, client):
    key = storage_key(ws.id, "01j0000000000000000000000b", "ghost.gcode")
    url = get_storage().presign_put(key, 3, 60).url
    assert_404(client.put(rel(url), data=b"abc", content_type="application/octet-stream"))
    assert not get_storage().path_for(key).exists()


def test_put_over_declared_size(ws, make_file, client):
    f = make_file(ws, status=File.Status.PENDING, body=b"0123", upload=False)
    url = rel(put_url(f))
    r = client.put(url, data=b"0123456789", content_type="application/octet-stream")
    assert r.status_code == 413 and r.json()["error"]["code"] == "too_large"
    # A lying Content-Length is capped too: the body is read only up to the declared length.
    r = client.put(url, data=b"0123456789", content_type="application/octet-stream", CONTENT_LENGTH="4")
    assert r.status_code == 200
    assert get_storage().path_for(f.storage_key).read_bytes() == b"0123"
    blobs = get_storage().blobs_dir
    assert not [p for p in blobs.iterdir() if p.name.startswith(".upload-")]


def test_put_short_body_is_partial(ws, make_file, client):
    """A smaller body is stored as-is; complete then catches the size mismatch."""
    f = make_file(ws, status=File.Status.PENDING, body=b"0123456789", upload=False)
    r = client.put(rel(put_url(f)), data=b"0123", content_type="application/octet-stream")
    assert r.status_code == 200
    assert get_storage().head_size(f.storage_key) == 4


def test_put_requires_length(ws, pending, client):
    url = rel(put_url(pending))
    r = client.put(url, data=b"", content_type="application/octet-stream", CONTENT_LENGTH="")
    assert r.status_code == 411 and r.json()["error"]["code"] == "length_required"
    r = client.put(url, data=BODY, content_type="application/octet-stream", CONTENT_LENGTH="-1")
    assert r.status_code == 400


def test_put_expired(ws, pending, client):
    assert_404(client.put(rel(put_url(pending, ttl=-5)), data=BODY, content_type="application/octet-stream"))


def test_put_row_deleted_while_streaming(ws, pending, client, monkeypatch):
    """If the row disappears mid-upload, the object is removed again."""
    from apps.files import blob_views

    real_replace = blob_views.os.replace

    def replace_then_delete_row(src, dst):
        real_replace(src, dst)
        File.objects.filter(pk=pending.pk).delete()

    monkeypatch.setattr(blob_views.os, "replace", replace_then_delete_row)
    assert_404(client.put(rel(put_url(pending)), data=BODY, content_type="application/octet-stream"))
    assert not get_storage().path_for(pending.storage_key).exists()


def test_other_methods(ws, pending, client):
    assert client.post(rel(put_url(pending)), data=BODY, content_type="application/octet-stream").status_code == 405
    assert client.delete(rel(put_url(pending))).status_code == 405


def test_404_on_s3_backend(ws, pending, client, settings):
    url = rel(put_url(pending))
    settings.STORAGE_BACKEND = "s3"
    settings.S3_BUCKET = "b"
    settings.S3_REGION = "us-east-1"
    assert_404(client.get(url))
    assert_404(client.put(url, data=BODY, content_type="application/octet-stream"))
