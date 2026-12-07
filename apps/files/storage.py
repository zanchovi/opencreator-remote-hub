"""Pre-signed URL storage (PROTOCOL.md 6.2 Files and storage). Owned by the files ticket; used by jobs.

Two backends behind one interface:
- S3Storage: any S3-compatible store (Cloudflare R2, AWS, MinIO). URLs are signed against S3_PUBLIC_ENDPOINT so
  browsers and printers can reach them; HEAD/DELETE go to S3_ENDPOINT (may be an internal address).
- LocalStorage: blobs under DATA_DIR/blobs, served by /blob/<key>?exp=&sig= (apps.files.blob_views), where
  sig = HMAC-SHA256(DATA_DIR/blob_hmac.key, f"{method}\\n{key}\\n{exp}").
"""
import hashlib
import hmac
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from django.conf import settings

log = logging.getLogger(__name__)

KEY_RE = re.compile(r"w/[0-9a-z]{26}/[0-9a-z]{26}/[A-Za-z0-9._ -]{1,120}")
HMAC_KEY_FILE = "blob_hmac.key"
HMAC_KEY_LEN = 32
_SIG_RE = re.compile(r"[0-9a-f]{64}")
_EXP_RE = re.compile(r"[0-9]{1,12}")


@dataclass(frozen=True)
class Presigned:
    method: str          # "PUT" | "GET"
    url: str
    headers: dict
    expires_at: int      # unix seconds


def strip_query(url: str) -> str:
    """For logs: pre-signed URLs are logged without their query string (PROTOCOL.md 6.2)."""
    return url.split("?", 1)[0]


def storage_key(workspace_id: str, file_id: str, filename: str) -> str:
    return f"w/{workspace_id}/{file_id}/{filename}"


# --- S3-compatible (Cloudflare R2, AWS, MinIO) -----------------------------------------------------


class S3Storage:
    """Constructing the clients does no network I/O; only head_size/delete talk to the endpoint."""

    def __init__(self, endpoint: str, public_endpoint: str, bucket: str, access_key: str, secret_key: str,
                 region: str):
        import boto3
        from botocore.config import Config

        self.bucket = bucket

        def client(url):
            return boto3.client(
                "s3",
                endpoint_url=url or None,
                region_name=region,
                aws_access_key_id=access_key or None,
                aws_secret_access_key=secret_key or None,
                config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
            )

        self.client = client(endpoint)
        # SigV4 signs the Host header, so URLs must be signed for the host that will receive them.
        self.signer = self.client if (public_endpoint or endpoint) == endpoint else client(public_endpoint)

    def _presign(self, op: str, params: dict, ttl_s: int) -> tuple[str, int]:
        expires_at = int(time.time()) + ttl_s
        url = self.signer.generate_presigned_url(op, Params={"Bucket": self.bucket, **params}, ExpiresIn=ttl_s)
        return url, expires_at

    def presign_put(self, key: str, size: int, ttl_s: int) -> Presigned:
        # ContentLength is part of the signature, so the PUT must carry exactly `size` bytes.
        # The browser sets Content-Length itself, hence no headers.
        url, expires_at = self._presign("put_object", {"Key": key, "ContentLength": size}, ttl_s)
        log.debug("presigned PUT %s", strip_query(url))
        return Presigned("PUT", url, {}, expires_at)

    def presign_get(self, key: str, ttl_s: int) -> Presigned:
        url, expires_at = self._presign("get_object", {"Key": key}, ttl_s)
        log.debug("presigned GET %s", strip_query(url))
        return Presigned("GET", url, {}, expires_at)

    def head_size(self, key: str) -> int | None:
        """Object size, or None if it doesn't exist."""
        from botocore.exceptions import ClientError

        try:
            return int(self.client.head_object(Bucket=self.bucket, Key=key)["ContentLength"])
        except ClientError as e:
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status == 404 or e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


# --- local, HMAC-signed /blob URLs ------------------------------------------------------------------


class LocalStorage:
    """Blobs in DATA_DIR/blobs (0700). The key file and the blobs directory are created on first use, not at
    construction."""

    def __init__(self, data_dir, public_url: str):
        self.data_dir = Path(data_dir)
        self.blobs_dir = self.data_dir / "blobs"
        self.public_url = public_url.rstrip("/")
        self._hmac_key: bytes | None = None
        self._lock = threading.Lock()

    # -- secrets and directories --

    def _key(self) -> bytes:
        if self._hmac_key is None:
            with self._lock:
                if self._hmac_key is None:
                    self._hmac_key = self._load_or_create_key()
        return self._hmac_key

    def _load_or_create_key(self) -> bytes:
        from apps.core.secrets import ensure_secret_file  # 0600 file, 0700 dir, atomic first write

        return ensure_secret_file(self.data_dir / HMAC_KEY_FILE, HMAC_KEY_LEN)

    def ensure_blobs_dir(self) -> Path:
        if not self.blobs_dir.is_dir():
            os.makedirs(self.blobs_dir, mode=0o700, exist_ok=True)
            os.chmod(self.blobs_dir, 0o700)
        return self.blobs_dir

    # -- signing --

    def _sig(self, method: str, key: str, exp: int) -> str:
        return hmac.new(self._key(), f"{method}\n{key}\n{exp}".encode(), hashlib.sha256).hexdigest()

    def sign_url(self, method: str, key: str, ttl_s: int) -> Presigned:
        exp = int(time.time()) + ttl_s
        url = f"{self.public_url}/blob/{quote(key)}?exp={exp}&sig={self._sig(method, key, exp)}"
        log.debug("presigned %s %s", method, strip_query(url))
        return Presigned(method, url, {}, exp)

    def verify(self, method: str, key: str, exp, sig) -> bool:
        """Constant-time signature check; False when malformed or expired."""
        if not isinstance(sig, str) or not _SIG_RE.fullmatch(sig):
            return False
        if isinstance(exp, str):
            if not _EXP_RE.fullmatch(exp):
                return False
            exp = int(exp)
        if not isinstance(exp, int) or isinstance(exp, bool):
            return False
        valid = hmac.compare_digest(self._sig(method, key, exp), sig)
        return valid and exp >= int(time.time())

    def path_for(self, key: str) -> Path:
        """Filesystem path of a blob. ValueError unless key matches the 6.2 regex and resolves to exactly
        DATA_DIR/blobs/<key> (no '.'/'..' components, no symlinks on the way)."""
        if not isinstance(key, str) or not KEY_RE.fullmatch(key):
            raise ValueError("invalid storage key")
        root = os.path.realpath(self.blobs_dir)
        expected = os.path.join(root, *key.split("/"))
        if os.path.realpath(expected) != expected or os.path.commonpath([root, expected]) != root:
            raise ValueError("storage key escapes the blobs directory")
        return Path(expected)

    # -- storage interface --

    def presign_put(self, key: str, size: int, ttl_s: int) -> Presigned:
        self.path_for(key)
        return self.sign_url("PUT", key, ttl_s)

    def presign_get(self, key: str, ttl_s: int) -> Presigned:
        self.path_for(key)
        return self.sign_url("GET", key, ttl_s)

    def head_size(self, key: str) -> int | None:
        try:
            st = os.stat(self.path_for(key))
        except FileNotFoundError:
            return None
        return st.st_size

    def delete(self, key: str) -> None:
        path = self.path_for(key)
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        # Drop the now-empty w/<workspace>/<file_id> directory; leave anything else alone.
        try:
            os.rmdir(path.parent)
        except OSError:
            pass


# --- selection --------------------------------------------------------------------------------------

_cache: dict[tuple, object] = {}
_cache_lock = threading.Lock()


def _config() -> tuple:
    backend = settings.STORAGE_BACKEND
    if backend == "s3":
        return ("s3", settings.S3_ENDPOINT, settings.S3_PUBLIC_ENDPOINT, settings.S3_BUCKET, settings.S3_ACCESS_KEY,
                settings.S3_SECRET_KEY, settings.S3_REGION)
    if backend == "local":
        return ("local", str(settings.DATA_DIR), settings.SITE_URL)
    raise ValueError(f"unknown STORAGE_BACKEND {backend!r}")


def get_storage():
    """S3Storage (R2) or LocalStorage per settings.STORAGE_BACKEND. Methods:
    presign_put(key, size, ttl_s) -> Presigned; presign_get(key, ttl_s) -> Presigned;
    head_size(key) -> int | None; delete(key) -> None.
    One instance per configuration (settings overridden in tests get their own)."""
    cfg = _config()
    storage = _cache.get(cfg)
    if storage is None:
        with _cache_lock:
            storage = _cache.get(cfg)
            if storage is None:
                storage = S3Storage(*cfg[1:]) if cfg[0] == "s3" else LocalStorage(*cfg[1:])
                _cache[cfg] = storage
    return storage
