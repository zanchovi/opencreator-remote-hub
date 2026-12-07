"""/api/v1/files (PROTOCOL.md 6.1): upload init and completion, called by static/js/upload.js.
Session auth + CSRF (CsrfViewMiddleware). Errors are {"error": {"code", "message"}}."""
import json
import re
from functools import wraps

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.http import Http404, JsonResponse
from django.template.defaultfilters import filesizeformat
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.core.audit import audit
from apps.core.http import ApiError, error_response  # noqa: F401 - error_response is also used by blob_views
from apps.core.ids import new_id
from apps.core.ratelimit import hit
from apps.workspaces.models import Role, Workspace
from apps.workspaces.perms import get_scoped, require_role

from .models import File
from .names import sanitize_filename
from .services import complete_upload
from .storage import get_storage, storage_key

MIB = 1024 * 1024
FILES_PER_MINUTE = 30
# Per-user daily byte budget: hit() counts events, so each upload spends ceil(size / DAILY_UNIT) events
# against a limit of DAILY_BUDGET / DAILY_UNIT per day (20 GiB in 64 MiB units; at most MAX_FILE_MB/64 calls).
DAILY_UNIT = 64 * MIB
DAILY_BUDGET = 20 * 1024 * MIB
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[0-9a-z]{26}")
CREATE_FIELDS = {"workspace_id", "filename", "size", "sha256"}


def _fmt_bytes(n: int) -> str:
    return filesizeformat(n)


def api_view(view):
    """Signed-in users only; ApiError and Http404 become JSON errors (404 never says whether the id exists)."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return error_response(401, "unauthorized", "sign in first")
        try:
            resp = view(request, *args, **kwargs)
        except ApiError as e:
            return error_response(e.status, e.code, e.message, e.headers)
        except Http404:
            return error_response(404, "not_found", "not found")
        resp["Cache-Control"] = "no-store"
        return resp

    return wrapper


def file_json(f: File) -> dict:
    return {"file_id": f.id, "filename": f.filename, "size": f.size, "sha256": f.sha256, "status": f.status,
            "created_at": int(f.created_at.timestamp())}


def _parse_create(request) -> dict:
    try:
        body = json.loads(request.body or b"null")
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "bad_request", "body must be JSON") from None
    if not isinstance(body, dict) or set(body) != CREATE_FIELDS:
        raise ApiError(400, "bad_request", "expected exactly workspace_id, filename, size, sha256")
    if not isinstance(body["workspace_id"], str) or not _ID.fullmatch(body["workspace_id"]):
        raise Http404  # not an id we could have issued; same answer as someone else's workspace
    if not isinstance(body["filename"], str) or len(body["filename"]) > 1024:
        raise ApiError(400, "bad_filename", "filename not allowed")
    size = body["size"]
    if not isinstance(size, int) or isinstance(size, bool):
        raise ApiError(400, "bad_request", "size must be an integer")
    if not isinstance(body["sha256"], str) or not _SHA256.fullmatch(body["sha256"]):
        raise ApiError(400, "bad_request", "sha256 must be 64 lowercase hex characters")
    return body


@require_POST
@api_view
def create_file(request):
    if not hit(f"files:create:{request.user.id}", FILES_PER_MINUTE, 60):
        audit("files.create_rate_limited", user=request.user.id)
        raise ApiError(429, "rate_limited", "too many uploads, wait a minute", {"Retry-After": "60"})
    body = _parse_create(request)
    membership = require_role(request.user, body["workspace_id"], Role.OPERATOR)
    try:
        filename = sanitize_filename(body["filename"])
    except ValueError:
        raise ApiError(400, "bad_filename", "filename not allowed (.gcode, .gco, .g or .3mf; letters, digits, "
                                            "'._ -'; at most 120 characters)") from None
    max_mb = settings.MAX_FILE_MB
    if not 1 <= body["size"] <= max_mb * MIB:
        raise ApiError(400, "too_large", f"size must be 1 byte to {max_mb} MiB")

    workspace_id = membership.workspace_id
    size = body["size"]
    file_id = new_id()
    key = storage_key(workspace_id, file_id, filename)
    # Lock the workspace row so concurrent creates can't both pass the quota / pending checks.
    with transaction.atomic():
        Workspace.objects.select_for_update().get(pk=workspace_id)
        files = File.objects.filter(workspace_id=workspace_id)
        used = files.aggregate(total=Sum("size"))["total"] or 0
        quota = settings.WORKSPACE_QUOTA_MB * MIB
        if used + size > quota:
            audit("files.quota_exceeded", user=request.user.id, workspace=workspace_id)
            raise ApiError(413, "quota", f"This workspace is out of space ({_fmt_bytes(used)} of "
                                         f"{_fmt_bytes(quota)} used). Delete files you no longer need.")
        if files.filter(status=File.Status.PENDING).count() >= settings.MAX_PENDING_UPLOADS:
            raise ApiError(429, "too_many_pending", "Too many uploads in progress for this workspace. "
                                                    "Wait for them to finish, or delete the incomplete ones.")
        units = -(-size // DAILY_UNIT)
        day = timezone.now().strftime("%Y%m%d")
        if not all([hit(f"files:bytes:{request.user.id}:{day}", DAILY_BUDGET // DAILY_UNIT, 86400)
                    for _ in range(units)]):
            audit("files.daily_budget_exceeded", user=request.user.id)
            raise ApiError(429, "daily_limit", "Daily upload limit reached (20 GiB per day). Try again tomorrow.",
                           {"Retry-After": "3600"})
        upload = get_storage().presign_put(key, size, settings.UPLOAD_URL_TTL_S)
        File.objects.create(id=file_id, workspace_id=workspace_id, uploaded_by=request.user, filename=filename,
                            size=size, sha256=body["sha256"], storage_key=key, status=File.Status.PENDING)
    audit("files.create", user=request.user.id, workspace=workspace_id, file=file_id, size=body["size"])
    return JsonResponse({"file_id": file_id,
                         "upload": {"method": upload.method, "url": upload.url, "headers": upload.headers,
                                    "expires_at": upload.expires_at}}, status=201)


@require_POST
@api_view
def complete_file(request, file_id: str):
    f = get_scoped(File.objects, request.user, file_id, Role.OPERATOR)
    result = complete_upload(f)
    if result == "not_uploaded":
        raise ApiError(400, "not_uploaded", "the file has not been uploaded")
    if result == "expired":
        raise ApiError(400, "expired", "this upload is too old to complete; upload the file again")
    if result == "size_mismatch":
        audit("files.size_mismatch", user=request.user.id, file=f.id)
        raise ApiError(400, "size_mismatch", "uploaded size does not match the declared size")
    if result == "gone":
        raise Http404
    f.refresh_from_db()
    return JsonResponse({"file": file_json(f)})
