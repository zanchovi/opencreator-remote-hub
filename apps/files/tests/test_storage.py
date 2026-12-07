"""Storage backends (PROTOCOL.md 6.2): S3 via moto, local HMAC-signed blobs. Ported from the FastAPI hub."""
import os
import stat
import time
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from moto import mock_aws

from apps.files.storage import LocalStorage, S3Storage, get_storage, strip_query

BUCKET = "ocr-files"
WS, FILE = "01j0000000000000000000000a", "01j0000000000000000000000b"
KEY = f"w/{WS}/{FILE}/benchy test.gcode"


def make_s3(endpoint="", public_endpoint=""):
    return S3Storage(endpoint, public_endpoint, BUCKET, "test-access", "test-secret", "us-east-1")


@pytest.fixture
def s3():
    with mock_aws():
        st = make_s3()
        st.client.create_bucket(Bucket=BUCKET)
        yield st


@pytest.fixture
def local(tmp_path):
    return LocalStorage(tmp_path / "data", "https://hub.test/")


# --- S3 --------------------------------------------------------------------------------------------


def test_s3_presign_put_signs_content_length(s3):
    before = int(time.time())
    req = s3.presign_put(KEY, 5, 600)
    assert req.method == "PUT" and req.headers == {}
    assert before + 600 <= req.expires_at <= int(time.time()) + 600
    parts = urlsplit(req.url)
    q = parse_qs(parts.query)
    assert parts.path == f"/{BUCKET}/w/{WS}/{FILE}/benchy%20test.gcode"    # path-style addressing
    assert q["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert q["X-Amz-Expires"] == ["600"]
    # The length is part of the signature: real S3/R2 reject a PUT of any other size.
    assert "content-length" in q["X-Amz-SignedHeaders"][0].split(";")


def test_s3_round_trip_head_delete(s3):
    put = s3.presign_put(KEY, 5, 600)
    assert requests.put(put.url, data=b"hello").status_code == 200
    assert s3.head_size(KEY) == 5
    get = s3.presign_get(KEY, 300)
    assert get.method == "GET"
    assert parse_qs(urlsplit(get.url).query)["X-Amz-Expires"] == ["300"]
    r = requests.get(get.url)
    assert r.status_code == 200 and r.content == b"hello"
    s3.delete(KEY)
    assert s3.head_size(KEY) is None
    s3.delete(KEY)                                  # deleting a missing object is fine


def test_s3_head_missing_is_none(s3):
    assert s3.head_size(f"w/{WS}/{FILE}/nope.gcode") is None


def test_s3_signs_for_public_endpoint():
    """URLs go to S3_PUBLIC_ENDPOINT (what browsers and printers reach); API calls to S3_ENDPOINT."""
    st = make_s3("http://minio:9000", "https://files.example.com")
    assert urlsplit(st.presign_get(KEY, 60).url).netloc == "files.example.com"
    assert urlsplit(st.presign_put(KEY, 5, 60).url).netloc == "files.example.com"
    assert st.client.meta.endpoint_url == "http://minio:9000"
    same = make_s3("https://acct.r2.cloudflarestorage.com", "")
    assert same.signer is same.client
    assert urlsplit(same.presign_get(KEY, 60).url).netloc == "acct.r2.cloudflarestorage.com"


def test_get_storage_dispatch(settings, tmp_path):
    settings.STORAGE_BACKEND = "s3"
    settings.S3_BUCKET = BUCKET
    settings.S3_REGION = "us-east-1"
    assert isinstance(get_storage(), S3Storage)
    assert get_storage() is get_storage()                       # one instance per configuration
    settings.STORAGE_BACKEND = "local"
    st = get_storage()
    assert isinstance(st, LocalStorage)
    assert not os.path.exists(settings.DATA_DIR / "blob_hmac.key")   # nothing created at construction
    settings.STORAGE_BACKEND = "ftp"
    with pytest.raises(ValueError):
        get_storage()


def test_strip_query():
    assert strip_query("https://x/y/z?X-Amz-Signature=abc") == "https://x/y/z"


# --- local -----------------------------------------------------------------------------------------


def _q(url):
    q = parse_qs(urlsplit(url).query)
    return q["exp"][0], q["sig"][0]


def test_local_sign_verify(local, tmp_path):
    req = local.presign_get(KEY, 600)
    parts = urlsplit(req.url)
    assert f"{parts.scheme}://{parts.netloc}" == "https://hub.test"
    assert parts.path == f"/blob/w/{WS}/{FILE}/benchy%20test.gcode"
    exp, sig = _q(req.url)
    assert int(exp) == req.expires_at
    assert local.verify("GET", KEY, exp, sig)
    assert local.verify("GET", KEY, int(exp), sig)
    assert not local.verify("PUT", KEY, exp, sig)                       # method is signed
    assert not local.verify("GET", KEY.replace("benchy", "other"), exp, sig)   # key is signed
    assert not local.verify("GET", KEY, str(int(exp) + 1), sig)        # exp is signed
    tampered = ("0" if sig[0] != "0" else "1") + sig[1:]
    assert not local.verify("GET", KEY, exp, tampered)
    assert not local.verify("GET", KEY, exp, sig.upper())
    assert not local.verify("GET", KEY, "", sig)
    assert not local.verify("GET", KEY, "-1", sig)
    assert not local.verify("GET", KEY, True, sig)
    assert not local.verify("GET", KEY, exp, None)
    keyfile = tmp_path / "data" / "blob_hmac.key"
    assert keyfile.stat().st_size == 32
    assert stat.S_IMODE(keyfile.stat().st_mode) == 0o600


def test_local_key_persists(local, tmp_path):
    req = local.presign_put(KEY, 10, 600)
    again = LocalStorage(tmp_path / "data", "https://hub.test")
    assert again.verify("PUT", KEY, *_q(req.url))


def test_local_expired(local):
    req = local.presign_get(KEY, -1)
    assert not local.verify("GET", KEY, *_q(req.url))


@pytest.mark.parametrize("key", [
    "w/../x",
    f"w/{WS}/{FILE}/..",
    f"w/{WS}/{FILE}/.",
    f"w/{WS}/../{FILE}",
    "/etc/passwd",
    f"/w/{WS}/{FILE}/a.gcode",
    f"u/{WS}/{FILE}/a.gcode",                     # the old per-user prefix
    f"w/{WS}/{FILE}/a/b.gcode",
    f"w/{WS}/{FILE}/a;b.gcode",
    f"w/{WS}/{FILE}/a\nb.gcode",
    f"w/{WS.upper()}/{FILE}/a.gcode",
    f"w/{WS}/{FILE}/" + "a" * 121,
    "",
    None,
])
def test_local_path_for_rejects(local, key):
    with pytest.raises(ValueError):
        local.path_for(key)


def test_local_path_for_rejects_symlink(local, tmp_path):
    blobs = local.ensure_blobs_dir()
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, blobs / "w")
    with pytest.raises(ValueError):
        local.path_for(KEY)


def test_local_path_for_ok(local):
    p = local.path_for(KEY)
    assert str(p).startswith(os.path.realpath(local.blobs_dir) + os.sep)
    assert stat.S_IMODE(os.stat(local.ensure_blobs_dir()).st_mode) == 0o700


def test_local_presign_rejects_bad_key(local):
    with pytest.raises(ValueError):
        local.presign_get("w/../etc/passwd", 60)


def test_local_head_delete(local):
    p = local.path_for(KEY)
    p.parent.mkdir(parents=True)
    p.write_bytes(b"abc")
    assert local.head_size(KEY) == 3
    local.delete(KEY)
    assert local.head_size(KEY) is None
    assert not p.parent.exists()
    local.delete(KEY)
