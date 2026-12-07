"""/blob/<key>?exp=&sig= GET/PUT for the local storage backend (PROTOCOL.md 6.2 Files and storage).
Authorized by the HMAC signature alone (no session): browsers PUT uploads here, printers GET downloads.
Every refusal (s3 backend, bad or expired signature, bad key, no such object) is a 404."""
import os
import re
import secrets

from django.http import FileResponse, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .api_views import error_response
from .models import File
from .storage import LocalStorage, get_storage

CHUNK = 1024 * 1024
_CONTENT_LENGTH = re.compile(r"[0-9]{1,15}")
BLOB_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}


class _Reject(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _not_found():
    return _Reject(404, "not_found", "not found")


def _local_storage() -> LocalStorage:
    storage = get_storage()
    if not isinstance(storage, LocalStorage):
        raise _not_found()
    return storage


def _verify(storage: LocalStorage, request, method: str, key: str) -> None:
    # 404 like every other refusal (PROTOCOL.md 6.2: never 403): a bad, expired or other-method signature looks
    # the same as a missing object.
    if not storage.verify(method, key, request.GET.get("exp", ""), request.GET.get("sig", "")):
        raise _not_found()


def _path(storage: LocalStorage, key: str):
    try:
        return storage.path_for(key)
    except ValueError:
        raise _not_found() from None


@csrf_exempt  # authorized by the signature; there is no session to ride
@require_http_methods(["GET", "PUT"])
def blob(request, key: str):
    try:
        if request.method == "GET":
            return _get(request, key)
        return _put(request, key)
    except _Reject as e:
        return error_response(e.status, e.code, e.message)


def _get(request, key: str):
    storage = _local_storage()
    _verify(storage, request, "GET", key)
    path = _path(storage, key)
    if not path.is_file():
        raise _not_found()
    resp = FileResponse(open(path, "rb"), as_attachment=True, filename=path.name,
                        content_type="application/octet-stream")
    for k, v in BLOB_HEADERS.items():
        resp[k] = v
    return resp


def _put(request, key: str):
    storage = _local_storage()
    _verify(storage, request, "PUT", key)
    path = _path(storage, key)
    expected_size = File.objects.filter(storage_key=key, status=File.Status.PENDING).values_list("size", flat=True).first()
    if expected_size is None:
        raise _not_found()  # unknown key, or already complete: an upload URL is single-purpose

    raw_len = request.META.get("CONTENT_LENGTH") or None
    if raw_len is None:
        raise _Reject(411, "length_required", "Content-Length is required")
    if not _CONTENT_LENGTH.fullmatch(raw_len):
        raise _Reject(400, "bad_request", "invalid Content-Length")
    length = int(raw_len)
    if length > expected_size:
        raise _Reject(413, "too_large", "body exceeds the declared file size")

    blobs = storage.ensure_blobs_dir()
    tmp = blobs / f".upload-{secrets.token_hex(8)}"
    received = 0
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out:
            while received < length:
                try:
                    # The WSGI stream is limited to Content-Length, so a longer body is cut there.
                    chunk = request.read(min(CHUNK, length - received))
                except OSError:
                    raise _Reject(400, "incomplete_body", "client disconnected") from None
                if not chunk:
                    break
                received += len(chunk)
                out.write(chunk)
        if received != length:
            raise _Reject(400, "incomplete_body", "body shorter than Content-Length")
        os.makedirs(path.parent, mode=0o700, exist_ok=True)
        os.replace(tmp, path)
        # The row may have been deleted (or purged) while the body streamed: don't leave an orphan.
        if not File.objects.filter(storage_key=key).exists():
            storage.delete(key)
            raise _not_found()
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    resp = HttpResponse(status=200)
    resp["Cache-Control"] = "no-store"
    return resp
