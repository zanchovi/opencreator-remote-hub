"""Sign-up, sign-in, email verification, passwords, sessions, settings and first-admin setup."""

from django.conf import settings
from django.contrib import messages
from axes.models import AccessAttempt
from django.contrib.auth import authenticate
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from apps.accounts import services
from apps.accounts.auth import ip_fingerprint
from apps.accounts.forms import (LoginForm, PasswordChangeForm, PasswordResetForm, SetPasswordForm, SettingsForm,
                                 SetupForm, SignupForm)
from apps.accounts.models import SetupToken, SiteInvite, User
from apps.core import email as core_email
from apps.core import ratelimit
from apps.core.audit import audit
from apps.core.ids import sha256_hex
from apps.printers import revocation
from apps.workspaces import services as ws_services
from apps.workspaces.middleware import SESSION_KEY as WORKSPACE_SESSION_KEY
from apps.workspaces.models import WorkspaceInvite

BACKEND = "django.contrib.auth.backends.ModelBackend"
PENDING_VERIFY = "accounts_pending_verify"  # user id that proved its password but isn't verified yet
PENDING_WINVITE = "accounts_pending_winvite"  # workspace invite id that joins once PENDING_VERIFY is verified
BAD_LOGIN = "That email and password don't match. Check them and try again."
TOO_MANY = "Too many tries. Wait a minute, then try again."
TOO_MANY_HOUR = "You've done that a few times already. Wait an hour, then try again."
LOGOUT_ALL_LIMIT = 3  # per user per hour: each one scans every live session (services.end_sessions)
PASSWORD_CHANGE_LIMIT = 5  # per user per hour, every attempt


def _safe_next(request) -> str:
    """The `next` target, only if it stays on this host (no open redirect)."""
    target = request.POST.get("next") or request.GET.get("next") or ""
    if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()},
                                                  require_https=request.is_secure()):
        return target
    return ""


def _sign_in(request, user) -> None:
    auth_login(request, user, backend=BACKEND)  # cycles the session key
    ws_services.ensure_personal(user)  # covers users made by createsuperuser


# --- Sign in / out ----------------------------------------------------------------------------


WARN_AFTER_FAILURES = 3  # the sign-in page starts warning about the lockout from this many wrong tries


def _failed_attempts(request, email: str) -> int:
    """Wrong passwords axes has counted for this email from this address (0 when none or axes can't say)."""
    try:
        attempt = AccessAttempt.objects.filter(username=email, ip_address=ratelimit.client_ip(request)).first()
    except Exception:  # the warning is a courtesy: never let it break sign-in
        return 0
    return attempt.failures_since_start if attempt else 0


def _login_ctx(form, target, error=None, attempts=0):
    return {"form": form, "next": target, "error": error, "registration": settings.REGISTRATION,
            "lockout_warning": WARN_AFTER_FAILURES <= attempts < settings.AXES_FAILURE_LIMIT,
            "lockout_limit": settings.AXES_FAILURE_LIMIT}


@never_cache
@sensitive_post_parameters("password")
@require_http_methods(["GET", "POST"])
def login_view(request):
    target = _safe_next(request)
    if request.user.is_authenticated:
        return redirect(target or settings.LOGIN_REDIRECT_URL)
    form = LoginForm(request.POST or None)
    if request.method == "POST":
        user = None
        email = request.POST.get("username", "").strip().lower()
        if form.is_valid():
            # Through axes: failures count per email + IP, and a locked-out attempt becomes the 429 page.
            user = authenticate(request, username=form.cleaned_data["username"], password=form.cleaned_data["password"])
        if user is None:
            audit("login_fail", ip=ip_fingerprint(request), user=ratelimit.hash_value(email)[:12])
            return render(request, "accounts/login.html",
                          _login_ctx(form, target, BAD_LOGIN, _failed_attempts(request, email)))
        if services.needs_verification(user):
            request.session[PENDING_VERIFY] = user.pk
            request.session.pop(PENDING_WINVITE, None)  # belonged to whoever signed up here before
            audit("login_unverified", user=user.pk, ip=ip_fingerprint(request))
            return redirect("accounts:verify_pending")
        _sign_in(request, user)
        audit("login_success", user=user.pk, ip=ip_fingerprint(request))
        return redirect(target or settings.LOGIN_REDIRECT_URL)
    return render(request, "accounts/login.html", _login_ctx(form, target))


@require_POST
def logout_view(request):
    if request.user.is_authenticated:
        audit("logout", user=request.user.pk, ip=ip_fingerprint(request))
    auth_logout(request)
    messages.info(request, "You're signed out.")
    return redirect(_safe_next(request) or settings.LOGOUT_REDIRECT_URL)


@login_required
@require_POST
def logout_everywhere(request):
    user = request.user
    if not ratelimit.hit(f"logout_all:{user.pk}", LOGOUT_ALL_LIMIT, 3600):
        audit("logout_everywhere_rate_limited", user=user.pk, ip=ip_fingerprint(request))
        messages.error(request, TOO_MANY_HOUR)
        return redirect("accounts:settings")
    ended = services.end_sessions(user)
    revocation.revoke_user_mqtt([user])
    audit("logout_everywhere", user=user.pk, sessions=ended, ip=ip_fingerprint(request))
    auth_logout(request)
    messages.success(request, "You're signed out on every device, including this one.")
    return redirect(settings.LOGOUT_REDIRECT_URL)


# --- Sign up ----------------------------------------------------------------------------------


class _Rollback(Exception):
    def __init__(self, reason):
        self.reason = reason


def _signup_gate(site_invite, w_invite, site_token, w_token):
    """None when the sign-up form may be shown, else the reason the page is closed."""
    mode = settings.REGISTRATION
    if mode == "closed":
        return "closed"
    if mode == "invite" and site_invite is None and w_invite is None:
        return "invalid" if (site_token or w_token) else "invite_only"
    return None


def _create_account(form, site_token, site_invite, w_token, w_invite):
    """Returns (user or None, accepted membership or None, deferred invite id or ""). None user means the email is
    already registered.

    A workspace invite only proves the email once the email is verified. So when verification is required the
    invite is not accepted here: its id rides in the signed verification link and verify_view accepts it. Until
    then the invite stays pending; the new account can't sign in, and the invite can't open a second sign-up
    (that email is taken now)."""
    email = form.cleaned_data["email"]
    mode = settings.REGISTRATION
    use_winvite = w_invite is not None and w_invite.email == email
    defer = use_winvite and services.verification_required()
    if mode == "invite" and not use_winvite and not (site_invite and site_invite.email in ("", email)):
        raise _Rollback("wrong_email")
    if User.objects.filter(email=email).exists():
        return None, None, ""
    try:
        with transaction.atomic():
            if mode == "invite" and not use_winvite and services.consume_site_invite(site_token, email) is None:
                raise _Rollback("invalid")
            try:
                with transaction.atomic():
                    user = User.objects.create_user(
                        email, form.cleaned_data["password1"], display_name=form.cleaned_data["display_name"]
                    )
            except IntegrityError:  # registered a moment ago by a concurrent request
                raise _Rollback("exists") from None
            if mode == "invite" and not use_winvite:
                SiteInvite.objects.filter(token_hash=sha256_hex(site_token)).update(used_by=user)
            ws_services.ensure_personal(user)
            joined, deferred = None, ""
            if defer:
                if ws_services.pending_invite(w_token) is not None:  # not cancelled while the form was open
                    deferred = w_invite.pk
                elif mode == "invite":  # the workspace invite was the only thing letting them in
                    raise _Rollback("invalid")
            elif use_winvite:
                try:
                    joined = ws_services.accept_invite(w_token, user)
                except ws_services.WorkspaceError:
                    if mode == "invite":
                        raise _Rollback("invalid") from None
    except _Rollback as e:
        if e.reason == "exists":
            return None, None, ""
        raise
    return user, joined, deferred


@never_cache
@sensitive_post_parameters("password1", "password2")
@require_http_methods(["GET", "POST"])
def signup_view(request, token=None):
    site_token = token or request.GET.get("invite") or request.POST.get("invite") or ""
    w_token = request.GET.get("winvite") or request.POST.get("winvite") or ""
    if request.user.is_authenticated:
        if w_token:
            return redirect("workspaces:invite", token=w_token)
        return redirect(settings.LOGIN_REDIRECT_URL)
    site_invite = services.peek_site_invite(site_token)
    w_invite = ws_services.pending_invite(w_token)
    closed = _signup_gate(site_invite, w_invite, site_token, w_token)
    if closed:
        return render(request, "accounts/signup_closed.html", {"reason": closed})

    bound_email = w_invite.email if w_invite else (site_invite.email if site_invite else "")
    form = SignupForm(request.POST or None, bound_email=bound_email)
    ctx = {"form": form, "invite": site_token if site_invite else "", "winvite": w_token if w_invite else "",
           "has_workspace_invite": w_invite is not None,
           "bad_invite": bool((site_token or w_token) and site_invite is None and w_invite is None)}
    if request.method == "GET":
        return render(request, "accounts/signup.html", ctx)

    if not ratelimit.hit(f"signup:ip:{ratelimit.client_ip(request)}", 5, 60):
        audit("signup_rate_limited", ip=ip_fingerprint(request))
        form.is_valid()
        form.add_error(None, TOO_MANY)
        return render(request, "accounts/signup.html", ctx, status=429)
    if not form.is_valid():
        return render(request, "accounts/signup.html", ctx)

    try:
        user, joined, deferred = _create_account(form, site_token, site_invite, w_token, w_invite)
    except _Rollback as e:
        if e.reason == "wrong_email":
            form.add_error("email", "Use the email address your invite was sent to.")
            return render(request, "accounts/signup.html", ctx)
        return render(request, "accounts/signup_closed.html", {"reason": "invalid"})

    if user is None:
        # Already registered: same outcome page as a new account waiting for verification, nothing revealed here.
        User(email=form.cleaned_data["email"]).set_password(form.cleaned_data["password1"])  # similar timing
        if settings.EMAIL_ENABLED:
            core_email.send_templated(
                [form.cleaned_data["email"]], "email/accounts_signup_existing",
                {"login_url": f"{settings.SITE_URL}{reverse('accounts:login')}",
                 "reset_url": f"{settings.SITE_URL}{reverse('accounts:password_reset')}"},
            )
        audit("signup_existing", ip=ip_fingerprint(request))
        return render(request, "accounts/signup_done.html")

    audit("signup", user=user.pk, mode=settings.REGISTRATION, workspace_invite=int(joined is not None),
          invite_deferred=int(bool(deferred)), ip=ip_fingerprint(request))
    services.send_verification(user, deferred)
    if services.verification_required():
        request.session[PENDING_VERIFY] = user.pk
        if deferred:
            request.session[PENDING_WINVITE] = deferred  # so a resent link still carries it
        else:
            request.session.pop(PENDING_WINVITE, None)
        return render(request, "accounts/signup_done.html")
    _sign_in(request, user)
    if joined is not None:
        request.session[WORKSPACE_SESSION_KEY] = joined.workspace_id
        messages.success(request, f"Welcome! You've joined {joined.workspace.name}.")
    else:
        messages.success(request, "Welcome! Your account is ready.")
    return redirect(settings.LOGIN_REDIRECT_URL)


# --- Email verification -----------------------------------------------------------------------


@never_cache
@require_http_methods(["GET"])
def verify_view(request, token):
    user, invite_id = services.read_verify_token(token)
    if user is None:
        return render(request, "accounts/verify_invalid.html", status=400)
    if user.email_verified_at is None:
        User.objects.filter(pk=user.pk, email_verified_at__isnull=True).update(email_verified_at=timezone.now())
        user.refresh_from_db(fields=["email_verified_at"])
        audit("email_verified", user=user.pk)
    if request.session.get(PENDING_VERIFY) == user.pk:
        del request.session[PENDING_VERIFY]
        request.session.pop(PENDING_WINVITE, None)
    joined = _accept_deferred_invite(request, user, invite_id) if invite_id else None
    if joined is not None:
        messages.success(request, f"Thanks, your email is confirmed. You've joined {joined.workspace.name}.")
    else:
        messages.success(request, "Thanks, your email is confirmed.")
    if request.user.is_authenticated:
        return redirect(settings.LOGIN_REDIRECT_URL)
    return redirect("accounts:login")


def _accept_deferred_invite(request, user, invite_id):
    """The workspace invite a sign-up waited on, now that the email is proven. The membership, or None."""
    try:
        joined = ws_services.accept_invite_by_id(invite_id, user)
    except ws_services.WorkspaceError:
        # Opening the link again after joining is fine; anything else means the invite went away meanwhile.
        if not WorkspaceInvite.objects.filter(pk=invite_id, accepted_by=user).exists():
            audit("workspace_invite_deferred_failed", user=user.pk, invite=invite_id)
            messages.info(request, "Your workspace invite has expired or was cancelled. Ask for a new one.")
        return None
    if request.user.is_authenticated and request.user.pk == user.pk:
        request.session[WORKSPACE_SESSION_KEY] = joined.workspace_id
    return joined


def _pending_user(request):
    if request.user.is_authenticated:
        return request.user
    pk = request.session.get(PENDING_VERIFY)
    return User.objects.filter(pk=pk, is_active=True).first() if pk else None


@never_cache
@require_http_methods(["GET", "POST"])
def verify_pending(request):
    """'Confirm your email' with a resend button: for a signed-in user, or one who just proved their password but
    can't sign in until they verify."""
    user = _pending_user(request)
    if user is None:
        return redirect("accounts:login")
    if user.email_verified_at is not None:
        messages.info(request, "Your email is already confirmed.")
        return redirect(settings.LOGIN_REDIRECT_URL if request.user.is_authenticated else "accounts:login")
    if request.method == "POST":
        if not settings.EMAIL_ENABLED:
            messages.error(request, "Email is off on this hub, so we can't send a link. Ask the hub admin for help.")
        elif not ratelimit.hit(f"verify:resend:{user.pk}", 3, 3600):
            audit("verify_resend_rate_limited", user=user.pk)
            messages.error(request, "We've sent a few links already. Check your spam folder, or try again in an hour.")
        else:
            invite_id = request.session.get(PENDING_WINVITE) if request.session.get(PENDING_VERIFY) == user.pk else None
            services.send_verification(user, invite_id)
            audit("verify_resent", user=user.pk)
            messages.success(request, f"We sent a new link to {user.email}.")
        return redirect("accounts:verify_pending")
    return render(request, "accounts/verify_pending.html", {"pending_user": user})


# --- Passwords --------------------------------------------------------------------------------


@method_decorator(never_cache, name="dispatch")
class PasswordResetView(auth_views.PasswordResetView):
    form_class = PasswordResetForm
    template_name = "accounts/password_reset.html"
    success_url = reverse_lazy("accounts:password_reset_done")

    def dispatch(self, request, *args, **kwargs):
        if not settings.EMAIL_ENABLED:
            return render(request, "accounts/password_reset_unavailable.html")
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        if not ratelimit.hit(f"pwreset:ip:{ratelimit.client_ip(self.request)}", 5, 60):
            audit("password_reset_rate_limited", ip=ip_fingerprint(self.request))
            form.add_error(None, TOO_MANY)
            return self.render_to_response(self.get_context_data(form=form), status=429)
        email = form.cleaned_data["email"].strip().lower()
        audit("password_reset_requested", ip=ip_fingerprint(self.request))
        if not ratelimit.hit(f"pwreset:email:{ratelimit.hash_value(email)}", 3, 3600):
            # Same page as a sent email: says nothing about the address.
            return redirect(self.success_url)
        return super().form_valid(form)


class PasswordResetDoneView(auth_views.PasswordResetDoneView):
    template_name = "accounts/password_reset_done.html"


class PasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    form_class = SetPasswordForm
    template_name = "accounts/password_reset_confirm.html"
    success_url = reverse_lazy("accounts:password_reset_complete")

    def form_valid(self, form):
        response = super().form_valid(form)
        user = form.user
        services.end_sessions(user)
        revocation.revoke_user_mqtt([user])
        audit("password_reset", user=user.pk, ip=ip_fingerprint(self.request))
        return response


class PasswordResetCompleteView(auth_views.PasswordResetCompleteView):
    template_name = "accounts/password_reset_complete.html"


class PasswordChangeView(auth_views.PasswordChangeView):
    form_class = PasswordChangeForm
    template_name = "accounts/password_change.html"
    success_url = reverse_lazy("accounts:settings")

    def post(self, request, *args, **kwargs):
        # Counted before the form runs: each attempt hashes a password and a success scans every session.
        if not ratelimit.hit(f"pwchange:{request.user.pk}", PASSWORD_CHANGE_LIMIT, 3600):
            audit("password_change_rate_limited", user=request.user.pk, ip=ip_fingerprint(request))
            messages.error(request, TOO_MANY_HOUR)
            form = self.get_form_class()(user=request.user)  # unbound: nothing is checked
            return self.render_to_response(self.get_context_data(form=form), status=429)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        response = super().form_valid(form)  # saves and keeps this session (update_session_auth_hash)
        user = form.user
        ended = services.end_sessions(user, keep=self.request.session.session_key)
        revocation.revoke_user_mqtt([user])
        audit("password_changed", user=user.pk, sessions=ended, ip=ip_fingerprint(self.request))
        messages.success(self.request, "Your password is changed. Any other devices have been signed out.")
        return response


# --- Settings ---------------------------------------------------------------------------------


@login_required
@require_http_methods(["GET", "POST"])
def settings_view(request):
    form = SettingsForm(request.POST or None, instance=request.user)
    if request.method == "POST" and form.is_valid():
        form.save()
        audit("account_settings_saved", user=request.user.pk)
        messages.success(request, "Your settings are saved.")
        return redirect("accounts:settings")
    return render(request, "accounts/settings.html", {"form": form})


# --- First admin ------------------------------------------------------------------------------


def _setup_open(token_hash: str) -> bool:
    return (not User.objects.filter(is_staff=True).exists()
            and SetupToken.objects.filter(token_hash=token_hash).exists())


@never_cache
@sensitive_post_parameters("password1", "password2")
@require_http_methods(["GET", "POST"])
def setup_view(request, token):
    token_hash = sha256_hex(token)
    if not _setup_open(token_hash):
        # A friendly page, still a 404 so it says nothing a stranger could use.
        return render(request, "accounts/setup_used.html",
                      {"used": User.objects.filter(is_staff=True).exists()}, status=404)
    form = SetupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"]
        if User.objects.filter(email=email).exists():
            form.add_error("email", "That email already has an account here. Use a different one.")
        else:
            try:
                with transaction.atomic():
                    # Deleting the row claims the token: a second request racing on it deletes nothing.
                    claimed, _ = SetupToken.objects.filter(token_hash=token_hash).delete()
                    if not claimed or User.objects.filter(is_staff=True).exists():
                        raise Http404
                    user = User.objects.create_superuser(email, form.cleaned_data["password1"],
                                                         email_verified_at=timezone.now())
                    SetupToken.objects.all().delete()
            except IntegrityError:
                form.add_error("email", "That email already has an account here. Use a different one.")
            else:
                _sign_in(request, user)
                audit("setup_admin_created", user=user.pk, ip=ip_fingerprint(request))
                messages.success(request, "You're the admin of this hub now. Welcome!")
                return redirect(settings.LOGIN_REDIRECT_URL)
    return render(request, "accounts/setup.html", {"form": form})
