"""Printers: the home grid, the printer page, and Add printer (PROTOCOL.md 1.3, 6.2).

Every lookup is scoped to the user's workspaces (404 otherwise) and every action re-checks the role on the server.
Live updates and commands go browser -> broker (static/js/live.js); these views only render the last known status
and handle the few things that are plain form posts (rename, remove, pairing)."""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from apps.core.ratelimit import client_ip, hit
from apps.dashboard.forms import PairingCodeForm, RenameForm
from apps.dashboard.status import summarize
from apps.printers import claims
from apps.printers.models import Device, PairingClaim
from apps.printers.revocation import revoke_device
from apps.workspaces.models import Membership, Role
from apps.workspaces.perms import get_scoped, require_role

WRONG_CODE = ("That code didn't match a printer waiting to pair. "
              "Check the code on your printer; codes change every 10 minutes.")
TOO_MANY = "Too many tries. Wait a minute, then enter the code again."
TOO_MANY_HOUR = "Too many tries. Wait an hour, then enter the code again."
ADDED = "Printer added. It will show up online in a few seconds."
SESSION_KEY = "dashboard.add_printer"  # {"claim_id", "workspace_id"} between step 2 and step 3


def _owned_workspaces(user):
    return [m.workspace for m in Membership.objects.select_related("workspace")
            .filter(user=user, role=Role.OWNER).order_by("workspace__name")]


def _attention(card):
    """Sort key for the home grid: printers that need someone first (error, paused, offline), then printing, then idle."""
    if not card["online"]:
        rank = 2
    elif card["state_tone"] == "danger":
        rank = 0
    else:
        rank = {"paused": 1, "printing": 3}.get(card["state"], 4)
    return (rank, card["name"].casefold(), card["id"])


@login_required
def home(request):
    workspace = request.workspace
    devices = Device.objects.filter(workspace=workspace) if workspace else Device.objects.none()
    membership = getattr(request, "membership", None)
    return render(request, "dashboard/home.html", {
        "cards": sorted((summarize(d) for d in devices), key=_attention),
        # Only where a printer would actually land: the current workspace. Add printer explains the rest.
        "can_add": bool(membership and membership.role == Role.OWNER),
        "live": True,
    })


@login_required
def printer(request, device_id):
    device = get_scoped(Device.objects.select_related("workspace", "added_by"), request.user, device_id)
    membership = require_role(request.user, device.workspace_id)
    from apps.jobs.models import Job
    from apps.jobs.services import describe, status_label, status_tone

    jobs = [
        {"job": j, "label": status_label(j), "tone": status_tone(j), "description": describe(j)}
        for j in Job.objects.filter(device=device).order_by("-created_at")[:5]
    ]
    return render(request, "dashboard/printer.html", {
        "device": device,
        "s": summarize(device),
        "can_command": membership.at_least(Role.OPERATOR),
        "is_owner": membership.at_least(Role.OWNER),
        "rename_form": RenameForm(initial={"name": device.name}),
        "jobs": jobs,
        "switch_next": reverse("dashboard:home"),
        "live": True,
    })


@login_required
@require_POST
def rename(request, device_id):
    device = get_scoped(Device.objects, request.user, device_id, Role.OWNER)
    form = RenameForm(request.POST)
    if form.is_valid() and form.cleaned_data["name"]:
        device.name = form.cleaned_data["name"]
        device.save(update_fields=["name"])
        messages.success(request, f"Renamed to {device.name}.")
    else:
        messages.error(request, "Enter a name of up to 64 characters.")
    return redirect("dashboard:printer", device_id=device.id)


@login_required
@require_http_methods(["GET", "POST"])
def remove(request, device_id):
    device = get_scoped(Device.objects.select_related("workspace"), request.user, device_id, Role.OWNER)
    if request.method == "POST":
        name = device.name
        revoke_device(device)
        messages.success(request, f"{name} was removed. To use it here again, pair it with a new code.")
        return redirect("dashboard:home")
    return render(request, "dashboard/printer_remove.html", {"device": device, "switch_next": reverse("dashboard:home")})


@login_required
@require_http_methods(["GET", "POST"])
def add_printer(request):
    """Steps 1 and 2: how to show a code on the printer, then type it in."""
    owned = _owned_workspaces(request.user)
    current = request.workspace
    default_ws = current.id if current and any(w.id == current.id for w in owned) else (owned[0].id if owned else None)
    if request.method == "POST" and owned:
        form = PairingCodeForm(request.POST, workspaces=owned)
        # Count every attempt, valid-looking or not: 10/min and 30/h per user, 60/min per IP. Guessing is held off
        # by the per-user limits and the 31^8 code space; there is no hub-wide limit anyone could use up.
        limited = None
        if not hit(f"pair-code:user:{request.user.pk}", 10, 60):
            limited = TOO_MANY
        elif not hit(f"pair-code:user-hour:{request.user.pk}", 30, 3600):
            limited = TOO_MANY_HOUR
        elif not hit(f"pair-code:ip:{client_ip(request)}", 60, 60):
            limited = TOO_MANY
        if limited:
            form.is_valid()
            form.errors.pop("code", None)
            form.add_error("code", limited)
        elif form.is_valid():
            workspace_id = form.cleaned_data["workspace"]
            require_role(request.user, workspace_id, Role.OWNER)  # choices are owner-only; re-check anyway
            claim = claims.find_claim(form.cleaned_data["code"])
            if claim is None:
                form.add_error("code", WRONG_CODE)
            else:
                request.session[SESSION_KEY] = {"claim_id": claim.pk, "workspace_id": workspace_id}
                return redirect("dashboard:add_printer_confirm")
        form.fields["code"].widget.attrs["autofocus"] = True  # back for another try: straight to the code
    else:
        form = PairingCodeForm(initial={"workspace": default_ws}, workspaces=owned)
    return render(request, "dashboard/add_printer.html", {
        "form": form, "owned": owned, "step": 2 if request.method == "POST" else 1,
    })


def _pending_claim(request):
    data = request.session.get(SESSION_KEY)
    if not isinstance(data, dict):
        return None, None
    claim = PairingClaim.objects.filter(
        pk=data.get("claim_id"), attached_at__isnull=True, expires_at__gt=timezone.now()
    ).first()
    return claim, data.get("workspace_id")


@login_required
@require_http_methods(["GET", "POST"])
def add_printer_confirm(request):
    """Step 3: is this your printer? Then attach the claim to the chosen workspace."""
    had_pending = SESSION_KEY in request.session
    claim, workspace_id = _pending_claim(request)
    if claim is None:
        request.session.pop(SESSION_KEY, None)
        if had_pending:  # it expired or was added from elsewhere meanwhile; same words as a wrong code
            messages.error(request, WRONG_CODE)
        return redirect("dashboard:add_printer")
    membership = require_role(request.user, workspace_id, Role.OWNER)
    if request.method == "POST":
        try:
            device = claims.attach_claim(claim, membership.workspace, request.user)
        except claims.ClaimError as e:
            request.session.pop(SESSION_KEY, None)
            # A full workspace is said as is; anything else (expired, lost race) reads like a wrong code.
            full = claims.TOO_MANY_DEVICES.format(limit=settings.MAX_DEVICES_PER_WORKSPACE)
            messages.error(request, full if str(e) == full else WRONG_CODE)
            return redirect("dashboard:add_printer")
        request.session.pop(SESSION_KEY, None)
        messages.success(request, ADDED)
        return redirect("dashboard:printer", device_id=device.id)
    return render(request, "dashboard/add_printer_confirm.html", {
        "claim": claim, "workspace": membership.workspace, "step": 3,
    })


@login_required
@require_POST
def add_printer_cancel(request):
    request.session.pop(SESSION_KEY, None)
    return redirect("dashboard:add_printer")
