"""Staff portal pages. Every view is staff_required (OTP-verified); every state change is a POST and audited."""

from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.tokens import default_token_generator
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from apps.accounts import services as account_services
from apps.accounts.forms import PasswordResetForm
from apps.accounts.models import SiteInvite, User
from apps.core import email as core_email
from apps.core.models import AuditEvent
from apps.jobs.models import Job
from apps.printers import revocation
from apps.printers.models import Device
from apps.workspaces.models import Membership, Workspace

from .auth import staff_audit, staff_required
from .broker import broker_health
from .forms import InviteForm, ResetLinkForm

PAGE_SIZE = 50


def _page(request, queryset):
    return Paginator(queryset, PAGE_SIZE).get_page(request.GET.get("page"))


# --- overview ---------------------------------------------------------------------------------------------

@staff_required
def overview(request):
    since = timezone.now() - timedelta(hours=24)
    stats = {
        "users": User.objects.count(),
        "workspaces": Workspace.objects.count(),
        "devices": Device.objects.count(),
        "online": Device.objects.filter(online=True).count(),
        "jobs_24h": Job.objects.filter(created_at__gte=since).count(),
    }
    return render(
        request,
        "staff/overview.html",
        {"stats": stats, "broker": broker_health(), "events": AuditEvent.objects.order_by("-created_at", "-id")[:20]},
    )


# --- users ------------------------------------------------------------------------------------------------

@staff_required
def users(request):
    q = request.GET.get("q", "").strip()[:254]
    qs = User.objects.order_by("-date_joined")
    if q:
        qs = qs.filter(email__icontains=q)
    return render(request, "staff/users.html", {"page": _page(request, qs), "q": q})


def _user_context(user, **extra):
    memberships = Membership.objects.filter(user=user).select_related("workspace").order_by("workspace__name")
    devices = (
        Device.objects.filter(workspace__memberships__user=user).select_related("workspace").distinct().order_by("name")
    )
    return {"u": user, "memberships": memberships, "devices": devices, **extra}


@staff_required
def user_detail(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    return render(request, "staff/user_detail.html", _user_context(user, reset_form=ResetLinkForm()))


def _require_power_over(request, user, action: str) -> None:
    """Only a superuser acts on another staff account: a staff member could otherwise take over or lock out a
    peer. Refused like a missing page, with an audit row."""
    if (user.is_staff or user.is_superuser) and not request.user.is_superuser:
        staff_audit(request, "staff.staff_target_refused", target=user.pk, action=action)
        raise Http404


def _back_to_user(user):
    return redirect("staff:user_detail", user_id=user.pk)


@staff_required
@require_POST
def user_deactivate(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    if user.pk == request.user.pk:
        messages.error(request, "You can't deactivate your own account.")
        return _back_to_user(user)
    _require_power_over(request, user, "deactivate")
    with transaction.atomic():
        User.objects.filter(pk=user.pk).update(is_active=False)
        sessions = account_services.end_sessions(user)
    revocation.revoke_user_mqtt([user])
    staff_audit(request, "staff.user_deactivate", target=user.pk, sessions=sessions)
    messages.success(request, "User deactivated and signed out everywhere.")
    return _back_to_user(user)


@staff_required
@require_POST
def user_reactivate(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    _require_power_over(request, user, "reactivate")
    User.objects.filter(pk=user.pk).update(is_active=True)
    staff_audit(request, "staff.user_reactivate", target=user.pk)
    messages.success(request, "User reactivated.")
    return _back_to_user(user)


@staff_required
@require_POST
def user_make_staff(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    # Granting staff is itself a staff-level power: superusers only (red-team 2026-12-07).
    if not request.user.is_superuser:
        staff_audit(request, "staff.staff_target_refused", target=user.pk, action="make_staff")
        raise Http404
    if not user.is_active:
        messages.error(request, "Reactivate this account before giving it staff access.")
        return _back_to_user(user)
    User.objects.filter(pk=user.pk).update(is_staff=True)
    staff_audit(request, "staff.make_staff", target=user.pk)
    messages.success(request, "Staff access granted. They set up two-factor sign-in on first login.")
    return _back_to_user(user)


@staff_required
@require_POST
def user_remove_staff(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    if user.pk == request.user.pk:
        messages.error(request, "You can't remove your own staff access.")
        return _back_to_user(user)
    _require_power_over(request, user, "remove_staff")
    User.objects.filter(pk=user.pk).update(is_staff=False)
    staff_audit(request, "staff.remove_staff", target=user.pk)
    messages.success(request, "Staff access removed.")
    return _back_to_user(user)


@staff_required
@require_POST
def user_send_reset(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    _require_power_over(request, user, "send_reset")
    if not settings.EMAIL_ENABLED:
        messages.error(request, "Email isn't configured; copy a reset link instead.")
        return _back_to_user(user)
    form = PasswordResetForm({"email": user.email})
    if form.is_valid():
        form.save(request=request)
    staff_audit(request, "staff.reset_sent", target=user.pk)
    messages.success(request, "Password reset email sent.")
    return _back_to_user(user)


@staff_required
@require_POST
def user_reset_link(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    _require_power_over(request, user, "reset_link")
    form = ResetLinkForm(request.POST)
    if not form.is_valid():
        return render(request, "staff/user_detail.html", _user_context(user, reset_form=form), status=400)
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    path = reverse("accounts:password_reset_confirm", args=[uid, default_token_generator.make_token(user)])
    staff_audit(request, "staff.reset_link", target=user.pk, reason=form.cleaned_data["reason"])
    response = render(request, "staff/user_detail.html",
                      _user_context(user, reset_link=f"{settings.SITE_URL}{path}", reset_form=ResetLinkForm()))
    response["Cache-Control"] = "private, no-store"
    return response


# --- invites ----------------------------------------------------------------------------------------------

def _unused_invites():
    return SiteInvite.objects.filter(used_at__isnull=True).order_by("-created_at")


@never_cache
@staff_required
@require_http_methods(["GET", "POST"])
def invites(request):
    context = {}
    form = InviteForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"].strip().lower() or None
        token, invite = account_services.create_site_invite(request.user, email=email)
        link = account_services.invite_url(token)
        emailed = False
        if email and settings.EMAIL_ENABLED:
            emailed = bool(
                core_email.send_templated(
                    [email], "staff/email/site_invite", {"invite_url": link, "expires_at": invite.expires_at}
                )
            )
        staff_audit(request, "staff.invite_create", invite=invite.pk, restricted=int(bool(email)), emailed=int(emailed))
        context.update(new_link=link, new_invite=invite, emailed=emailed)
        form = InviteForm()
    context.update(form=form, invites=_unused_invites(), now=timezone.now())
    return render(request, "staff/invites.html", context)


@staff_required
@require_POST
def invite_revoke(request, invite_id):
    invite = get_object_or_404(SiteInvite, pk=invite_id, used_at__isnull=True)
    invite.delete()
    staff_audit(request, "staff.invite_revoke", invite=invite_id)
    messages.success(request, "Invite revoked.")
    return redirect("staff:invites")


# --- workspaces -------------------------------------------------------------------------------------------

@staff_required
def workspaces(request):
    q = request.GET.get("q", "").strip()[:80]
    qs = Workspace.objects.annotate(
        member_count=Count("memberships", distinct=True), device_count=Count("devices", distinct=True)
    ).order_by("-created_at")
    if q:
        qs = qs.filter(name__icontains=q)
    return render(request, "staff/workspaces.html", {"page": _page(request, qs), "q": q})


@staff_required
def workspace_detail(request, workspace_id):
    ws = get_object_or_404(Workspace, pk=workspace_id)
    return render(
        request,
        "staff/workspace_detail.html",
        {
            "ws": ws,
            "members": ws.memberships.select_related("user").order_by("created_at"),
            "devices": ws.devices.all(),
            "jobs": ws.jobs.select_related("device")[:20],
        },
    )


# --- devices ----------------------------------------------------------------------------------------------

@staff_required
def devices(request):
    q = request.GET.get("q", "").strip()[:80]
    qs = Device.objects.select_related("workspace").order_by("-created_at")
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(workspace__name__icontains=q))
    return render(request, "staff/devices.html", {"page": _page(request, qs), "q": q})


@never_cache
@staff_required
@require_http_methods(["GET", "POST"])
def device_revoke(request, device_id):
    device = get_object_or_404(Device.objects.select_related("workspace"), pk=device_id)
    if request.method == "GET":
        return render(request, "staff/device_revoke.html", {"device": device})
    workspace_id = device.workspace_id
    revocation.revoke_device(device)
    staff_audit(request, "staff.device_revoke", device=device_id, workspace=workspace_id)
    messages.success(request, "Device revoked.")
    return redirect("staff:devices")


# --- audit ------------------------------------------------------------------------------------------------

@staff_required
def audit_log(request):
    event = request.GET.get("event", "").strip()[:60]
    qs = AuditEvent.objects.order_by("-created_at", "-id")
    if event:
        qs = qs.filter(event=event)
    names = AuditEvent.objects.order_by("event").values_list("event", flat=True).distinct()
    return render(request, "staff/audit.html", {"page": _page(request, qs), "event": event, "names": names})
