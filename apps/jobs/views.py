"""Job history for the current workspace and live job status (HTMX polling until a terminal state)."""
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render
from django.views.decorators.http import require_GET

from apps.files.views import current_membership
from apps.printers.models import Device
from apps.workspaces.models import Role
from apps.workspaces.perms import get_scoped

from .models import Job
from .services import describe, status_label, status_tone

LIST_LIMIT = 100
FAILED_STATUSES = {Job.Status.REJECTED, Job.Status.FAILED}
STATUS_FILTERS = {
    # Still being delivered to the printer.
    "active": (Job.Status.SENT, Job.Status.ACCEPTED, Job.Status.DOWNLOADING),
    # Delivered: on the printer, in its queue, or printing.
    "done": (Job.Status.STORED, Job.Status.QUEUED, Job.Status.PRINTING),
    "failed": tuple(FAILED_STATUSES),
}
# The Status filter in words a person would use: Active = still on its way to the printer, Done = delivered.
STATUS_CHOICES = [("", "All"), ("active", "Active"), ("failed", "Failed"), ("done", "Done")]


def status_context(job: Job) -> dict:
    failed = job.status in FAILED_STATUSES
    return {"job": job, "label": status_label(job), "badge": f"badge-{status_tone(job)}",
            "terminal": job.status in Job.TERMINAL, "failed": failed,
            "description": describe(job) if failed else ""}


@login_required
@require_GET
def job_list(request):
    membership = current_membership(request)
    devices = list(Device.objects.filter(workspace_id=membership.workspace_id).order_by("name", "created_at"))
    jobs = Job.objects.filter(workspace_id=membership.workspace_id).select_related("device", "created_by")
    device = None
    device_id = request.GET.get("device", "")
    if device_id:
        device = next((d for d in devices if d.id == device_id), None)
        if device is None:
            raise Http404
        jobs = jobs.filter(device=device)
    status = request.GET.get("status", "")
    if status not in STATUS_FILTERS:
        status = ""
    if status:
        jobs = jobs.filter(status__in=STATUS_FILTERS[status])
    rows = [status_context(j) for j in jobs.order_by("-created_at")[:LIST_LIMIT]]
    return render(request, "jobs/list.html", {"rows": rows, "devices": devices, "device": device,
                                              "status": status, "status_choices": STATUS_CHOICES,
                                              "workspace": membership.workspace})


@login_required
@require_GET
def job_detail(request, job_id: str):
    job = get_scoped(Job.objects.select_related("device", "file", "created_by"), request.user, job_id, Role.VIEWER)
    return render(request, "jobs/detail.html", status_context(job))


@login_required
@require_GET
def job_status(request, job_id: str):
    job = get_scoped(Job.objects, request.user, job_id, Role.VIEWER)
    resp = render(request, "jobs/_status.html", status_context(job))
    resp["Cache-Control"] = "no-store"
    return resp
