"""Staff sign-in: email + password, then mandatory TOTP (or a recovery code); first-time TOTP enrollment."""

import base64
import re

import qrcode
import qrcode.image.svg
from django.contrib.auth import authenticate
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST
from django_otp import login as otp_login
from django_otp import verify_token
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from .auth import STAFF_SESSION_AGE, is_verified_staff, staff_audit

INVALID_CREDENTIALS = "Invalid credentials"
INVALID_CODE = "Invalid code"
THROTTLED = "Too many attempts. Wait a moment, then try again."
RECOVERY_CODE_COUNT = 10

MAX_USERNAME_LEN = 254
MAX_PASSWORD_LEN = 4096
_TOTP_RE = re.compile(r"^\d{6}$")
_RECOVERY_RE = re.compile(r"^[a-z0-9]{8,16}$")


def _safe_next(request) -> str:
    target = request.POST.get("next") or request.GET.get("next") or ""
    if target and url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return target
    return ""


def _with_next(url: str, target: str) -> str:
    return f"{url}?{urlencode({'next': target})}" if target else url


def _destination(target: str) -> str:
    return target or reverse("staff:overview")


def _has_totp(user) -> bool:
    return TOTPDevice.objects.filter(user=user, confirmed=True).exists()


def _after_password(target: str, user) -> str:
    return _with_next(reverse("staff:verify" if _has_totp(user) else "staff:enroll"), target)


def _start_verified_session(request, device) -> None:
    otp_login(request, device)
    request.session.cycle_key()  # new session id at the privilege change
    request.session.set_expiry(STAFF_SESSION_AGE)


def _staff_user_or_none(request):
    """The signed-in staff user, None when anonymous; 404 for a signed-in non-staff user."""
    user = request.user
    if not user.is_authenticated:
        return None
    if not (user.is_active and user.is_staff):
        raise Http404
    return user


@never_cache
@sensitive_post_parameters("password")
@require_http_methods(["GET", "POST"])
def login_view(request):
    target = _safe_next(request)
    if request.method == "GET":
        if is_verified_staff(request.user):
            return redirect(_destination(target))
        if request.user.is_authenticated and request.user.is_staff and request.user.is_active:
            return redirect(_after_password(target, request.user))
        return render(request, "staff/login.html", {"next": target})

    username = request.POST.get("username", "").strip().lower()
    password = request.POST.get("password", "")
    user = None
    if username and password and len(username) <= MAX_USERNAME_LEN and len(password) <= MAX_PASSWORD_LEN:
        # Through axes: failures are counted per username + IP and a lockout is answered by its handler.
        user = authenticate(request=request, username=username, password=password)
    if user is None or not user.is_active or not user.is_staff:
        # One message for every cause (unknown user, bad password, not staff): no account enumeration.
        staff_audit(request, "login_fail", portal="staff")
        return render(request, "staff/login.html", {"next": target, "error": INVALID_CREDENTIALS}, status=200)

    auth_login(request, user)  # cycles the session key
    request.session.set_expiry(STAFF_SESSION_AGE)
    staff_audit(request, "staff.password_ok")
    return redirect(_after_password(target, user))


def _candidate_devices(user, token: str):
    """Route by token shape so a mistyped TOTP code doesn't trip the recovery-code throttle and vice versa."""
    if _TOTP_RE.match(token):
        return list(TOTPDevice.objects.devices_for_user(user, confirmed=True))
    if _RECOVERY_RE.match(token):
        return list(StaticDevice.objects.devices_for_user(user, confirmed=True))
    return []


@never_cache
@sensitive_post_parameters("token")
@require_http_methods(["GET", "POST"])
def verify_view(request):
    target = _safe_next(request)
    user = _staff_user_or_none(request)
    if user is None:
        return redirect(_with_next(reverse("staff:login"), target))
    if user.is_verified():
        return redirect(_destination(target))
    if not _has_totp(user):
        return redirect(_with_next(reverse("staff:enroll"), target))
    if request.method == "GET":
        return render(request, "staff/verify.html", {"next": target})

    token = re.sub(r"[\s-]", "", request.POST.get("token", "")).lower()
    matched = None
    throttled = False
    for device in _candidate_devices(user, token):
        allowed, _ = device.verify_is_allowed()
        if not allowed:
            throttled = True
            continue
        matched = verify_token(user, device.persistent_id, token)  # locks the row; throttling and replay checks
        if matched is not None:
            break
    if matched is None:
        staff_audit(request, "otp_fail", portal="staff", throttled=int(throttled))
        return render(
            request,
            "staff/verify.html",
            {"next": target, "error": THROTTLED if throttled else INVALID_CODE},
            status=429 if throttled else 200,
        )

    _start_verified_session(request, matched)
    staff_audit(request, "staff.login", device=matched.__class__.__name__)
    return redirect(_destination(target))


def _qr_data_uri(url: str) -> str:
    image = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=8)
    return "data:image/svg+xml;base64," + base64.b64encode(image.to_string()).decode("ascii")


@never_cache
@sensitive_post_parameters("token")
@require_http_methods(["GET", "POST"])
def enroll_view(request):
    """First-time TOTP setup. Only offered while the user has no confirmed TOTP device, so a stolen password
    alone can never add a second factor to an account that already has one."""
    target = _safe_next(request)
    user = _staff_user_or_none(request)
    if user is None:
        return redirect(_with_next(reverse("staff:login"), target))
    if _has_totp(user):
        return redirect(_destination(target) if user.is_verified() else _with_next(reverse("staff:verify"), target))

    device = TOTPDevice.objects.filter(user=user, confirmed=False).first() or TOTPDevice.objects.create(
        user=user, name="staff", confirmed=False
    )
    error = ""
    if request.method == "POST":
        token = re.sub(r"\s", "", request.POST.get("token", ""))
        allowed, _ = device.verify_is_allowed()
        if not allowed:
            error = THROTTLED
        elif _TOTP_RE.match(token) and device.verify_token(token):
            if not device.confirmed:
                device.confirmed = True
                device.save(update_fields=["confirmed"])
            StaticDevice.objects.filter(user=user).delete()
            static = StaticDevice.objects.create(user=user, name="recovery", confirmed=True)
            codes = []
            for _i in range(RECOVERY_CODE_COUNT):
                code = StaticToken.random_token()
                static.token_set.create(token=code)
                codes.append(code)
            _start_verified_session(request, device)
            staff_audit(request, "staff.enroll")
            response = render(request, "staff/enroll_done.html", {"codes": codes, "next": _destination(target)})
            return response
        else:
            error = INVALID_CODE
        if error:
            staff_audit(request, "otp_fail", portal="staff", stage="enroll")

    secret = base64.b32encode(device.bin_key).decode("ascii")
    context = {
        "next": target,
        "error": error,
        "secret": " ".join(secret[i : i + 4] for i in range(0, len(secret), 4)),
        "qr": _qr_data_uri(device.config_url),
    }
    return render(request, "staff/enroll.html", context, status=429 if error == THROTTLED else 200)


@never_cache
@require_POST
def logout_view(request):
    if request.user.is_authenticated:
        staff_audit(request, "staff.logout")
    auth_logout(request)  # flushes the session, including the OTP device id
    return redirect("staff:login")
