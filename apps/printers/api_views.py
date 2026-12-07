"""JSON endpoints (PROTOCOL.md 6.1): the agent API (1.3 pairing, 1.4 device token, 1.5 unpair), the dashboard's
GET /mqtt/token and the JWKS. Errors are {"error": {"code", "message"}}; messages never echo input or secrets."""
import base64
import binascii
import hmac
import json
import logging
import re
import time
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import HttpResponse, JsonResponse
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from apps.core.audit import audit
from apps.core.http import ApiError, error_response
from apps.core.ids import format_code, new_code, random_token, sha256_hex
from apps.core.ratelimit import client_ip, hit
from apps.printers import claims
from apps.printers.keys import get_keystore
from apps.printers.models import Device, PairingClaim
from apps.printers.revocation import revoke_device
from apps.printers.tokens import mint_device_token, user_token_and_devices

log = logging.getLogger(__name__)

MAX_BODY = 4096
POLL_INTERVAL_S = 3
NAME_MAX = 64
DEFAULT_NAME = "Printer"
WORKSPACE_NAME_MAX = 80
CODE_ATTEMPTS = 5
_MODEL_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
_VERSION_RE = re.compile(r"[0-9A-Za-z.+-]{1,32}")
_ID_RE = re.compile(r"[0-9a-z]{26}")
_DUMMY_HASH = sha256_hex("ocr-dummy-device-secret")


def _json(data, status: int = 200) -> JsonResponse:
    resp = JsonResponse(data, status=status)
    resp["Cache-Control"] = "no-store"
    return resp


def api_view(methods: tuple[str, ...], exempt: bool = True):
    """Method check + ApiError -> JSON. Agent endpoints are csrf_exempt (no session involved)."""

    def wrap(fn):
        def view(request, *args, **kwargs):
            if request.method not in methods:
                return error_response(405, "method_not_allowed", "method not allowed", {"Allow": ", ".join(methods)})
            try:
                return fn(request, *args, **kwargs)
            except ApiError as e:
                return error_response(e.status, e.code, e.message, e.headers)

        view.__name__ = fn.__name__
        view.__doc__ = fn.__doc__
        return csrf_exempt(view) if exempt else view

    return wrap


def _limit(key: str, limit: int, window_s: int) -> None:
    if not hit(key, limit, window_s):
        raise ApiError(429, "rate_limited", "too many requests", {"Retry-After": str(window_s)})


def _body(request) -> dict:
    """The JSON object body, at most MAX_BODY bytes."""
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_BODY:
        raise ApiError(413, "too_large", "request body too large")
    raw = request.body
    if len(raw) > MAX_BODY:
        raise ApiError(413, "too_large", "request body too large")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "bad_request", "body must be JSON") from None
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "body must be a JSON object")
    return data


def _opt_str(data: dict, field: str) -> str | None:
    value = data.get(field)
    if value is not None and not isinstance(value, str):
        raise ApiError(400, "bad_request", f"{field} must be a string")
    return value


def sanitize_name(value: str | None) -> str:
    """Drop control and non-printable characters, strip, cap at 64; default 'Printer'."""
    cleaned = "".join(ch for ch in (value or "") if ch.isprintable()).strip()[:NAME_MAX].strip()
    return cleaned or DEFAULT_NAME


def _match(regex, value: str | None) -> str:
    return value if value and regex.fullmatch(value) else ""


def _add_url() -> str:
    try:
        path = reverse("dashboard:add_printer")
    except NoReverseMatch:
        path = "/printers/add/"
    return settings.SITE_URL + path


# --- pairing (1.3) ---------------------------------------------------------------------------------


@api_view(("POST",))
def create_claim(request):
    ip = client_ip(request)
    _limit(f"claims:ip:{ip}", 10, 60)
    _limit(f"claims:ip-hour:{ip}", 30, 3600)
    # Only requests within their IP's limits count here, so one IP cannot use up the hub-wide budget.
    _limit("claims:global", 5000, 3600)
    data = _body(request)
    name = sanitize_name(_opt_str(data, "name"))
    model = _match(_MODEL_RE, _opt_str(data, "model"))
    version = _match(_VERSION_RE, _opt_str(data, "agent_version"))
    secret = random_token(32)
    expires = timezone.now() + timedelta(seconds=settings.CLAIM_TTL_S)
    for _ in range(CODE_ATTEMPTS):
        code = new_code(8)
        try:
            with transaction.atomic():
                claim = PairingClaim.objects.create(
                    code_hash=sha256_hex(code), secret_hash=sha256_hex(secret), name=name, model=model,
                    agent_version=version, source_ip=ip, expires_at=expires,
                )
            break
        except IntegrityError:
            continue  # code collision (unique code_hash): draw another
    else:
        log.error("could not allocate a unique pairing code in %s attempts", CODE_ATTEMPTS)
        raise ApiError(503, "unavailable", "try again later")
    return _json({
        "claim_id": claim.id, "claim_secret": secret, "code": format_code(code),
        "expires_at": int(expires.timestamp()), "poll_interval": POLL_INTERVAL_S,
        "server_time": int(time.time()), "add_url": _add_url(),
    }, status=201)


def _expired() -> ApiError:
    return ApiError(404, "expired", "claim expired or unknown")


def _collect(claim_id: str, device_id: str) -> str | None:
    """Give the attached claim's device a fresh secret and mark the claim collected. This repeats while the device
    has never fetched a token, because the agent may have lost the answer; each time the previous secret stops
    working. Returns the secret, or None if the device is gone or already fetched a token. The UPDATE's condition
    decides a race with /devices/token: either the token fetch marks the device seen first (and this matches
    nothing) or the secret changes first (and the token fetch's conditional update matches nothing)."""
    secret = random_token(32)
    if Device.objects.filter(pk=device_id, last_seen_at__isnull=True).update(secret_hash=sha256_hex(secret)) != 1:
        return None
    PairingClaim.objects.filter(pk=claim_id, collected_at__isnull=True).update(collected_at=timezone.now())
    return secret


@api_view(("POST",))
def poll_claim(request, claim_id: str):
    _limit(f"claims:poll:ip:{client_ip(request)}", 300, 60)   # an agent polls every ~3 s
    if not _ID_RE.fullmatch(claim_id):
        raise _expired()  # before any claim-keyed limit: attacker-chosen ids must not create rate rows
    if not PairingClaim.objects.filter(pk=claim_id).exists():
        raise _expired()  # well-formed but unknown ids must not create rate rows either
    _limit(f"claims:poll:{claim_id}", 120, 60)
    data = _body(request)
    secret = _opt_str(data, "claim_secret") or ""
    claim = None
    if 0 < len(secret) <= 128:
        claim = PairingClaim.objects.filter(pk=claim_id).first()
    expected = claim.secret_hash if claim is not None else _DUMMY_HASH
    ok = hmac.compare_digest(sha256_hex(secret), expected)
    if claim is None or not ok or not claims.poll_open(claim, timezone.now()):
        raise _expired()
    if claim.device_id is None:
        return _json({"status": "waiting"})
    with transaction.atomic():
        device_secret = _collect(claim.id, claim.device_id)
        if device_secret is None:
            raise _expired()  # leaving the atomic block by exception rolls back
        device = Device.objects.select_related("workspace").get(pk=claim.device_id)
    audit("device.paired", device=device.id, workspace=device.workspace_id, claim=claim.id,
          again=claim.collected_at is not None)
    return _json({
        "status": "paired", "device_id": device.id, "device_secret": device_secret,
        "mqtt_url": settings.MQTT_URL, "topic_prefix": settings.TOPIC_PREFIX,
        "workspace": device.workspace.name[:WORKSPACE_NAME_MAX],
    })


# --- device credentials (1.4, 1.5) -------------------------------------------------------------------


def _unauthorized() -> ApiError:
    return ApiError(401, "unauthorized", "invalid credentials", {"WWW-Authenticate": "Basic"})


def _parse_basic(request) -> tuple[str, str]:
    auth = request.META.get("HTTP_AUTHORIZATION", "")
    scheme, _, b64 = auth.partition(" ")
    if scheme.lower() != "basic" or not b64 or len(b64) > 512:
        raise _unauthorized()
    try:
        raw = base64.b64decode(b64.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise _unauthorized() from None
    device_id, sep, secret = raw.partition(":")
    if not sep or not device_id or not secret or len(device_id) > 26:
        raise _unauthorized()
    return device_id, secret


def _device_from_basic(request) -> Device:
    """Rate limit, parse Basic auth, verify the secret in constant time. 401 on anything wrong, including a
    device that was attached but has not collected its secret yet (empty secret_hash)."""
    _limit(f"device_token:ip:{client_ip(request)}", 60, 60)
    device_id, secret = _parse_basic(request)
    _limit(f"device_token:id:{device_id}", 30, 60)
    device = Device.objects.filter(pk=device_id).first()
    expected = device.secret_hash if device is not None and device.secret_hash else _DUMMY_HASH
    ok = hmac.compare_digest(sha256_hex(secret), expected)
    if device is None or not device.secret_hash or not ok:
        raise _unauthorized()
    return device


@api_view(("POST",))
def device_token(request):
    device = _device_from_basic(request)
    # Conditional on the secret just checked: a repeated pairing poll may have replaced it meanwhile (see _collect).
    if Device.objects.filter(pk=device.pk, secret_hash=device.secret_hash).update(last_seen_at=timezone.now()) != 1:
        raise _unauthorized()
    if device.last_seen_at is None:
        PairingClaim.objects.filter(device_id=device.pk).delete()  # first token: the pairing is complete
    token, expires_at, expires_in, username, client_id = mint_device_token(device)
    return _json({
        "token": token, "expires_in": expires_in, "expires_at": expires_at, "server_time": int(time.time()),
        "mqtt_url": settings.MQTT_URL, "username": username, "client_id": client_id,
        "topic_prefix": settings.TOPIC_PREFIX,
    })


@api_view(("DELETE",))
def device_self(request):
    device = _device_from_basic(request)
    revoke_device(device)
    return HttpResponse(status=204)


# --- dashboard (6.1) ---------------------------------------------------------------------------------


@api_view(("GET",), exempt=False)
def mqtt_token(request):
    user = request.user
    if not user.is_authenticated:
        raise ApiError(401, "unauthorized", "sign in required")
    _limit(f"mqtt_token:user:{user.pk}", 30, 60)
    (token, expires_at, expires_in, username, client_id), devices = user_token_and_devices(user)
    return _json({
        "token": token, "expires_in": expires_in, "expires_at": expires_at, "server_time": int(time.time()),
        "ws_url": settings.MQTT_WS_URL, "username": username, "client_id": client_id,
        "topic_prefix": settings.TOPIC_PREFIX, "devices": devices,
    })


@api_view(("GET",), exempt=False)
def jwks(request):
    resp = JsonResponse(get_keystore().jwks())
    resp["Cache-Control"] = "public, max-age=60"
    return resp
