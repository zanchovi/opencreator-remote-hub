"""Workspace pages. Every /w/<ws_id>/... view starts with require_role(), so a workspace the user isn't in is a 404,
and owner-only actions are 404 for viewers and operators too (PROTOCOL.md 6.2)."""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from apps.accounts.services import needs_verification, verification_required
from apps.workspaces import services
from apps.workspaces.forms import DeleteWorkspaceForm, InviteForm, RoleForm, WorkspaceNameForm
from apps.workspaces.middleware import SESSION_KEY, forget
from apps.workspaces.models import Membership, Role, WorkspaceInvite
from apps.workspaces.perms import require_role


def _use_workspace(request, ws_id) -> None:
    request.session[SESSION_KEY] = ws_id
    forget(request)


def _drop_workspace(request, ws_id) -> None:
    if request.session.get(SESSION_KEY) == ws_id:
        del request.session[SESSION_KEY]
    forget(request)


@login_required
@require_POST
def switch(request):
    m = require_role(request.user, request.POST.get("workspace_id", ""))
    _use_workspace(request, m.workspace_id)
    target = request.POST.get("next", "")
    if not (target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()},
                                                       require_https=request.is_secure())):
        target = reverse(settings.LOGIN_REDIRECT_URL)
    return redirect(target)


@login_required
@require_http_methods(["GET"])
def workspace_list(request):
    rows = (
        Membership.objects.select_related("workspace")
        .filter(user=request.user)
        .annotate(member_count=Count("workspace__memberships", distinct=True),
                  printer_count=Count("workspace__devices", distinct=True))
        .order_by("-workspace__is_personal", "workspace__name")
    )
    return render(request, "workspaces/list.html", {"rows": rows})


@login_required
@require_http_methods(["GET", "POST"])
def create(request):
    form = WorkspaceNameForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            ws = services.create_workspace(request.user, form.cleaned_data["name"])
        except services.WorkspaceError as e:
            form.add_error("name", str(e))
        else:
            _use_workspace(request, ws.pk)
            messages.success(request, f"{ws.name} is ready. Invite people or add a printer to get started.")
            return redirect("workspaces:members", ws_id=ws.pk)
    return render(request, "workspaces/create.html", {"form": form})


@login_required
@require_http_methods(["GET", "POST"])
def workspace_settings(request, ws_id):
    m = require_role(request.user, ws_id, Role.OWNER)
    ws = m.workspace
    rename_form = WorkspaceNameForm(initial={"name": ws.name})
    delete_form = DeleteWorkspaceForm(workspace=ws)
    status = 200
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "rename":
                rename_form = WorkspaceNameForm(request.POST)
                if rename_form.is_valid():
                    services.rename(ws, rename_form.cleaned_data["name"], request.user)
                    messages.success(request, "The workspace name is saved.")
                    return redirect("workspaces:settings", ws_id=ws.pk)
            elif action == "delete" and not ws.is_personal:
                delete_form = DeleteWorkspaceForm(request.POST, workspace=ws)
                if delete_form.is_valid():
                    name = ws.name
                    services.delete_workspace(ws, request.user)
                    _drop_workspace(request, ws_id)
                    messages.success(request, f"{name} is deleted. Its printers were unpaired.")
                    return redirect("workspaces:list")
        except services.WorkspaceError as e:
            messages.error(request, str(e))
            return redirect("workspaces:settings", ws_id=ws.pk)
        status = 400
    return render(request, "workspaces/settings.html", {
        "ws": ws, "membership": m, "rename_form": rename_form, "delete_form": delete_form,
        "printer_count": ws.devices.count(),
    }, status=status)


def _members_page(request, m, invite_form=None, status=200):
    ws = m.workspace
    is_owner = m.role == Role.OWNER
    members = list(Membership.objects.select_related("user").filter(workspace=ws).order_by("created_at", "pk"))
    for member in members:
        member.is_me = member.user_id == request.user.pk
        member.is_personal_owner = services.is_own_personal(ws, member.user)
    invites = []
    if is_owner:
        invites = (WorkspaceInvite.objects.select_related("invited_by")
                   .filter(workspace=ws, accepted_at__isnull=True).order_by("-created_at"))
    return render(request, "workspaces/members.html", {
        "ws": ws, "membership": m, "is_owner": is_owner, "members": members, "invites": invites,
        "invite_form": invite_form or InviteForm(), "roles": Role.choices,
        "can_leave": not services.is_own_personal(ws, request.user), "now": timezone.now(),
    }, status=status)


@login_required
@require_http_methods(["GET"])
def members(request, ws_id):
    return _members_page(request, require_role(request.user, ws_id))


@never_cache
@login_required
@require_POST
def member_invite(request, ws_id):
    m = require_role(request.user, ws_id, Role.OWNER)
    form = InviteForm(request.POST)
    if not form.is_valid():
        return _members_page(request, m, form, status=400)
    try:
        token, invite = services.invite_member(m.workspace, form.cleaned_data["email"], form.cleaned_data["role"],
                                               request.user)
    except services.WorkspaceError as e:
        form.add_error("email", str(e))
        return _members_page(request, m, form, status=400)
    # Shown once, right here: only the token's hash is stored, so the link can't be shown again later.
    return render(request, "workspaces/invite_created.html", {
        "ws": m.workspace, "invite": invite, "invite_url": services.invite_url(token),
        "emailed": settings.EMAIL_ENABLED,
        # Without verified emails, whoever holds the link can sign up as that address and join.
        "link_is_bearer": not verification_required(),
    })


@login_required
@require_POST
def member_role(request, ws_id, member_id):
    m = require_role(request.user, ws_id, Role.OWNER)
    form = RoleForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Choose a role.")
        return redirect("workspaces:members", ws_id=ws_id)
    try:
        changed = services.change_role(m.workspace, member_id, form.cleaned_data["role"], request.user)
    except services.WorkspaceError as e:
        messages.error(request, str(e))
    else:
        forget(request)
        messages.success(request, f"{changed.user.label} is now {changed.get_role_display().lower()}.")
    return redirect("workspaces:members", ws_id=ws_id)


@login_required
@require_POST
def member_remove(request, ws_id, member_id):
    m = require_role(request.user, ws_id, Role.OWNER)
    target = Membership.objects.select_related("user").filter(workspace_id=ws_id, pk=member_id).first()
    try:
        services.remove_member(m.workspace, member_id, request.user)
    except services.WorkspaceError as e:
        messages.error(request, str(e))
        return redirect("workspaces:members", ws_id=ws_id)
    if target is not None and target.user_id == request.user.pk:
        _drop_workspace(request, ws_id)
        messages.success(request, f"You left {m.workspace.name}.")
        return redirect("workspaces:list")
    messages.success(request, f"{target.user.label if target else 'They'} no longer has access to this workspace.")
    return redirect("workspaces:members", ws_id=ws_id)


@login_required
@require_POST
def invite_revoke(request, ws_id, invite_id):
    m = require_role(request.user, ws_id, Role.OWNER)
    try:
        services.revoke_invite(m.workspace, invite_id, request.user)
    except services.WorkspaceError as e:
        messages.error(request, str(e))
    else:
        messages.success(request, "The invite is cancelled. Its link no longer works.")
    return redirect("workspaces:members", ws_id=ws_id)


@login_required
@require_POST
def leave(request, ws_id):
    m = require_role(request.user, ws_id)
    try:
        services.leave_workspace(m.workspace, request.user)
    except services.WorkspaceError as e:
        messages.error(request, str(e))
        return redirect("workspaces:members", ws_id=ws_id)
    _drop_workspace(request, ws_id)
    messages.success(request, f"You left {m.workspace.name}.")
    return redirect("workspaces:list")


@never_cache
@require_http_methods(["GET", "POST"])
def invite_accept(request, token):
    """The link in an invite. The workspace name is shown only to a signed-in user whose email matches."""
    here = reverse("workspaces:invite", args=[token])
    if not request.user.is_authenticated:
        if request.method == "POST":
            return redirect(f"{reverse('accounts:login')}?{urlencode({'next': here})}")
        return render(request, "workspaces/invite_signed_out.html", {
            "login_url": f"{reverse('accounts:login')}?{urlencode({'next': here})}",
            "signup_url": f"{reverse('accounts:signup')}?{urlencode({'winvite': token})}"
            if settings.REGISTRATION != "closed" else "",
        })
    invite = services.pending_invite(token)
    if invite is None:
        return render(request, "workspaces/invite_invalid.html", {"reason": "gone"}, status=404)
    if invite.email.lower() != request.user.email.lower():
        return render(request, "workspaces/invite_invalid.html", {"reason": "wrong_email", "invite_url": here},
                      status=403)
    if needs_verification(request.user):
        return render(request, "workspaces/invite_invalid.html", {"reason": "unverified"}, status=403)
    if request.method == "POST":
        try:
            joined = services.accept_invite(token, request.user)
        except services.WorkspaceError as e:
            messages.error(request, str(e))
            return redirect("workspaces:list")
        _use_workspace(request, joined.workspace_id)
        messages.success(request, f"You've joined {joined.workspace.name} as {joined.get_role_display().lower()}.")
        return redirect(settings.LOGIN_REDIRECT_URL)
    existing = Membership.objects.filter(workspace=invite.workspace, user=request.user).first()
    return render(request, "workspaces/invite_accept.html", {"invite": invite, "existing": existing})
