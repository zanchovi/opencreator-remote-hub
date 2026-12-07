"""Sending a file to a printer: pre-sign a GET for it and publish job.download (PROTOCOL.md 5.2, 6.2)."""
import logging
import re
import uuid

from django.conf import settings
from django.http import Http404
from django.utils import timezone

from apps.core.audit import audit
from apps.core.ratelimit import hit
from apps.files.models import File
from apps.files.storage import get_storage
from apps.printers import publish
from apps.workspaces.models import Role
from apps.workspaces.perms import require_role

from .models import Job

log = logging.getLogger(__name__)

JOBS_PER_MINUTE = 30


class SendError(Exception):
    """The job could not be sent; str(e) is a message to show the user, `status` the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# One vocabulary for job statuses, used by every page that lists jobs. `rejected` reads as a failure: to the user
# there is no difference between the printer refusing the file and failing to take it.
LABELS = {
    Job.Status.SENT: "Sent",
    Job.Status.ACCEPTED: "Waiting to start",
    Job.Status.DOWNLOADING: "Downloading",
    Job.Status.STORED: "On the printer",
    Job.Status.QUEUED: "In the printer's queue",
    Job.Status.PRINTING: "Printing",
    Job.Status.REJECTED: "Failed",
    Job.Status.FAILED: "Failed",
}
TONES = {
    Job.Status.SENT: "info", Job.Status.ACCEPTED: "info", Job.Status.DOWNLOADING: "info",
    Job.Status.STORED: "ok", Job.Status.QUEUED: "ok", Job.Status.PRINTING: "ok",
    Job.Status.REJECTED: "danger", Job.Status.FAILED: "danger",
}
PROGRESS = {
    Job.Status.SENT: "Sent to the printer. Waiting for it to answer.",
    Job.Status.ACCEPTED: "The printer took the job and will start downloading the file.",
    Job.Status.DOWNLOADING: "The printer is downloading the file.",
    Job.Status.STORED: "The file is stored on the printer.",
    Job.Status.QUEUED: "The file was added to the printer's queue.",
    Job.Status.PRINTING: "The printer started printing the file.",
}
# Error codes the agent (PROTOCOL.md 5.1, 5.2) or the hub (offline, timeout, unavailable) put in `detail`.
FAILURES = {
    "busy": "The printer was busy printing. Try 'Add to printer queue'.",
    "disabled": "This printer is set to refuse files sent from the hub. Change it in the printer's remote.conf.",
    "offline": "The printer is offline. Turn it on (or check its network) and try again.",
    "timeout": "The printer stopped answering. Check that it is on and connected, then try again.",
    "unavailable": "Couldn't reach the printer service. Try again.",
    "expired": "The download link expired before the printer finished. Send the file again.",
    "bad_response": "The printer couldn't download the file from the hub. Try again.",
    "blocked_destination": "The printer refused to download from the hub's storage address. "
                           "Check download_allow_hosts in the printer's remote.conf.",
    "too_large": "The file is larger than this printer accepts. Check max_download_mb in its remote.conf.",
    "checksum": "The file arrived damaged. Send it again.",
    "unsafe_gcode": "The file contains commands this printer is set to refuse{where}. "
                    "Re-slice it or check its custom G-code.",
    "not_sliced": "This 3MF isn't sliced, so it has no G-code to print. In your slicer, slice it and export "
                  "the sliced file (OrcaSlicer/Bambu Studio: File > Export > Export plate sliced file, "
                  "which makes a .gcode.3mf), then upload that.",
    "quota": "The printer's space for files sent from the hub is full. Delete some of them and try again.",
    "no_space": "The printer is out of storage space. Free some space and try again.",
    "moonraker": "The printer's software couldn't take the file. Check the printer and try again.",
    "internal": "Something went wrong on the printer. Try again.",
    "rejected": "The printer refused the file.",
    "stale": "The command arrived too late. Check the printer's clock and try again.",
    "bad_request": "The printer couldn't use this file. Check its name and type, then try again.",
    "rate_limited": "The printer was receiving too many commands. Wait a moment and try again.",
}
UNKNOWN_FAILURE = "The printer couldn't take the file."
_LINE = re.compile(r"\bline (\d{1,9})\b")
OFFLINE_DETAIL = "offline: The printer is offline."
UNAVAILABLE_DETAIL = "unavailable: Couldn't reach the printer service."


def status_label(job: Job) -> str:
    """Short label for a job's status (a badge)."""
    return LABELS.get(job.status, job.status)


def status_tone(job: Job) -> str:
    """Badge tone for a job's status: info, ok or danger."""
    return TONES.get(job.status, "muted")


def describe(job: Job) -> str:
    """One plain sentence on where the job is or why it failed. A failure is told by the error code at the start
    of `detail` ("code: message", untrusted printer text); only a line number is taken from the message."""
    if job.status not in (Job.Status.REJECTED, Job.Status.FAILED):
        return PROGRESS.get(job.status, "")
    code, _, message = (job.detail or "").partition(":")
    code = code.strip()
    if code == "unsafe_gcode" and "Metadata/" in message:
        code = "not_sliced"  # agents before 0.1.1 reported an unsliced 3MF as unsafe_gcode
    if code == "unsafe_gcode":
        m = _LINE.search(message)
        return FAILURES[code].format(where=f" (line {m.group(1)})" if m else "")
    return FAILURES.get(code, UNKNOWN_FAILURE)


def _fail(job: Job, detail: str) -> None:
    """Mark a job that never reached the printer as failed (only from `sent`: a reply may already have moved it)."""
    Job.objects.filter(pk=job.pk, status=Job.Status.SENT).update(
        status=Job.Status.FAILED, detail=detail, updated_at=timezone.now())


def send_file(user, device, file, action) -> Job:
    """Create a Job sending `file` to `device`. Requires operator+ in the workspace that holds both (else Http404,
    never revealing which check failed). Raises SendError with a user-facing message otherwise.

    The Job row is written before the command is published, so the printer's replies always find it (call this in
    autocommit, not inside a transaction, so the row is committed by then). A command that can't be delivered
    leaves the job `failed` with the reason in `detail`."""
    if action not in Job.Action.values:
        raise SendError("Choose what the printer should do with the file.")
    require_role(user, device.workspace_id, Role.OPERATOR)
    require_role(user, file.workspace_id, Role.OPERATOR)
    if device.workspace_id != file.workspace_id:
        raise Http404
    # Re-read the file: its status and storage key come from the DB, never from the caller.
    current = File.objects.filter(pk=file.pk, workspace_id=device.workspace_id).first()
    if current is None:
        raise Http404
    if current.status != File.Status.COMPLETE:
        raise SendError("This file hasn't finished uploading.")
    if not hit(f"jobs:create:{user.id}", JOBS_PER_MINUTE, 60):
        audit("jobs.send_rate_limited", user=user.id)
        raise SendError("Too many files sent in the last minute. Wait a moment and try again.", status=429)

    url = get_storage().presign_get(current.storage_key, settings.JOB_URL_TTL_S)
    job = Job.objects.create(workspace_id=device.workspace_id, device=device, file=current, created_by=user,
                             filename=current.filename, action=action, cmd_id=uuid.uuid4().hex,
                             status=Job.Status.SENT)
    try:
        publish.publish_cmd(device.id, "job.download", {
            "url": url.url,
            "expires_at": url.expires_at,
            "filename": current.filename,
            "size": current.size,
            "sha256": current.sha256,
            "action": action,
        }, msg_id=job.cmd_id)
    except publish.DeviceOffline:
        log.info("job.download to device %s not sent: device offline", device.id)
        _fail(job, OFFLINE_DETAIL)
        audit("jobs.send_failed", user=user.id, device=device.id, file=current.id, job=job.id, reason="offline")
        raise SendError("Your printer is offline. Turn it on (or check its network) and try again.",
                        status=409) from None
    except publish.BrokerUnavailable:
        log.warning("job.download to device %s not sent: broker unavailable", device.id)
        _fail(job, UNAVAILABLE_DETAIL)
        audit("jobs.send_failed", user=user.id, device=device.id, file=current.id, job=job.id,
              reason="broker_unavailable")
        raise SendError("Couldn't reach the printer service, try again.", status=503) from None
    audit("jobs.send", user=user.id, workspace=device.workspace_id, device=device.id, file=current.id, job=job.id,
          action=action)
    return job
