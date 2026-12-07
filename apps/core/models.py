from django.db import models


class RateCounter(models.Model):
    """Fixed-window rate limit counter shared across processes (ported from a sibling Django project)."""

    key = models.CharField(max_length=64)  # sha256 of the logical key
    window = models.BigIntegerField()  # window index: epoch // window_seconds
    count = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["key", "window"], name="core_ratecounter_key_window")]


class AuditEvent(models.Model):
    event = models.CharField(max_length=60, db_index=True)
    fields = models.JSONField(default=dict)  # str -> str, values <= 300 chars
    role = models.CharField(max_length=6, blank=True)  # settings.ROLE at write time
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
