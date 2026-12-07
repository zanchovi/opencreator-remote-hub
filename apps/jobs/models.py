from django.conf import settings
from django.db import models

from apps.core.ids import new_id


class Job(models.Model):
    """A job.download command sent to a printer and its progress (PROTOCOL.md 5.2, 6.2)."""

    class Action(models.TextChoices):
        STORE = "store", "Store on printer"
        QUEUE = "queue", "Add to printer queue"
        PRINT = "print", "Print now"

    class Status(models.TextChoices):
        SENT = "sent"
        ACCEPTED = "accepted"
        REJECTED = "rejected"
        DOWNLOADING = "downloading"
        STORED = "stored"
        QUEUED = "queued"
        PRINTING = "printing"
        FAILED = "failed"

    TERMINAL = {Status.REJECTED, Status.STORED, Status.QUEUED, Status.PRINTING, Status.FAILED}

    id = models.CharField(primary_key=True, max_length=26, default=new_id, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="jobs")
    device = models.ForeignKey("printers.Device", on_delete=models.CASCADE, related_name="jobs")
    file = models.ForeignKey("files.File", null=True, on_delete=models.SET_NULL, related_name="jobs")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    filename = models.CharField(max_length=120)
    action = models.CharField(max_length=8, choices=Action.choices)
    cmd_id = models.CharField(max_length=32, unique=True)  # envelope id of the job.download command
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.SENT)
    detail = models.CharField(max_length=500, blank=True)  # agent error "code: message" (untrusted text)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
