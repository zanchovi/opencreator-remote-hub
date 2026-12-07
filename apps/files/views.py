"""Files pages for the current workspace: library, upload area, delete, send to printer."""
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.db.models import Sum
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.core.audit import audit
from apps.jobs.models import Job
from apps.jobs.services import SendError, send_file
from apps.printers.models import Device
from apps.workspaces.models import Role
from apps.workspaces.perms import get_scoped, require_role

from .models import File
from .names import ALLOWED_EXT
from .services import delete_file


def current_membership(request, minimum: str = Role.VIEWER):
    """The user's membership in the current workspace (CurrentWorkspaceMiddleware) with at least `minimum`."""
    workspace = getattr(request, "workspace", None)
    if workspace is None:
        raise Http404
    return require_role(request.user, workspace.id, minimum)


def _list_context(membership) -> dict:
    files = (File.objects.filter(workspace_id=membership.workspace_id)
             .select_related("uploaded_by").order_by("-created_at"))
    used = files.aggregate(total=Sum("size"))["total"] or 0
    return {"files": files, "workspace": membership.workspace, "can_operate": membership.at_least(Role.OPERATOR),
            "used_bytes": used, "quota_bytes": settings.WORKSPACE_QUOTA_MB * 1024 * 1024}


@login_required
@require_GET
def file_list(request):
    membership = current_membership(request)
    ctx = _list_context(membership)
    ctx.update(max_bytes=settings.MAX_FILE_MB * 1024 * 1024, max_mb=settings.MAX_FILE_MB,
               allowed_ext=", ".join(ALLOWED_EXT))
    return render(request, "files/list.html", ctx)


@login_required
@require_GET
def file_table(request):
    """The file table alone; upload.js asks HTMX to swap it in after an upload."""
    membership = current_membership(request)
    return render(request, "files/_table.html", _list_context(membership))


@login_required
@require_POST
def file_delete(request, file_id: str):
    f = get_scoped(File.objects, request.user, file_id, Role.OPERATOR)
    delete_file(f)
    audit("files.delete", user=request.user.id, workspace=f.workspace_id, file=f.id)
    messages.success(request, f"Deleted {f.filename}.")
    return redirect("files:list")


ACTION_HINTS = [
    (Job.Action.PRINT, "Print now", "Starts right away if the printer is free; otherwise it waits in the queue."),
    (Job.Action.QUEUE, "Add to printer queue", "Waits until you start the queue."),
    (Job.Action.STORE, "Store on printer", "Just copies the file; print it later from the printer."),
]


class SendForm(forms.Form):
    device = forms.ChoiceField(label="Printer", widget=forms.RadioSelect,
                               error_messages={"required": "Choose a printer.",
                                               "invalid_choice": "Choose a printer from the list."})
    action = forms.ChoiceField(
        label="What should the printer do?", choices=Job.Action.choices, initial=Job.Action.PRINT,
        widget=forms.RadioSelect,
        error_messages={"required": "Choose what the printer should do.",
                        "invalid_choice": "Choose what the printer should do."})

    def __init__(self, *args, devices=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["device"].choices = [(d.id, d.name) for d in devices]
        online = [d for d in devices if d.online]
        if len(online) == 1:
            self.fields["device"].initial = online[0].id


def _printer_state(device) -> tuple[str, str]:
    """(label, badge tone) for the printer list on the send page."""
    if not device.online:
        return "Offline", "muted"
    state = (device.last_status or {}).get("state") if isinstance(device.last_status, dict) else None
    if state == "printing":
        return "Printing", "info"
    if state == "paused":
        return "Paused", "warn"
    return "Online", "ok"


def _send_options(form, devices) -> dict:
    """What send.html renders: each printer with its state, and the three actions with a hint, with the user's
    current choice marked (their POST on a re-render, else the defaults)."""
    chosen_device, chosen_action = form["device"].value(), form["action"].value()
    printers = []
    for d in devices:
        label, tone = _printer_state(d)
        printers.append({"id": d.id, "name": d.name, "state": label, "tone": tone, "offline": not d.online,
                         "checked": d.online and d.id == chosen_device})
    actions = [{"value": v, "label": label, "hint": hint, "checked": v == chosen_action}
               for v, label, hint in ACTION_HINTS]
    return {"printers": printers, "actions": actions, "any_online": any(d.online for d in devices)}


@login_required
@require_http_methods(["GET", "POST"])
def file_send(request, file_id: str):
    f = get_scoped(File.objects, request.user, file_id, Role.OPERATOR)
    if f.status != File.Status.COMPLETE:
        raise Http404
    devices = list(Device.objects.filter(workspace_id=f.workspace_id).order_by("name", "created_at"))
    status = 200
    if request.method == "POST":
        device_id = request.POST.get("device", "")
        if device_id:
            # A printer outside the user's workspaces, or in a different one than the file: 404, like any lookup.
            device = get_scoped(Device.objects, request.user, device_id, Role.OPERATOR)
            if device.workspace_id != f.workspace_id:
                raise Http404
        form = SendForm(request.POST, devices=devices)
        if form.is_valid():
            device = next(d for d in devices if d.id == form.cleaned_data["device"])
            try:
                job = send_file(request.user, device, f, form.cleaned_data["action"])
            except SendError as e:
                form.add_error(None, str(e))
                status = e.status
            else:
                return redirect("jobs:detail", job_id=job.id)
        else:
            status = 400
    else:
        form = SendForm(devices=devices)
    return render(request, "files/send.html", {"file": f, "form": form, "devices": devices,
                                               **_send_options(form, devices)}, status=status)
