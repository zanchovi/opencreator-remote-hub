from django.conf import settings
from django.db import models

from apps.core.ids import new_id


class Device(models.Model):
    """A paired printer. Credentials: id + secret (only sha256 stored). PROTOCOL.md 1.3-1.5."""

    id = models.CharField(primary_key=True, max_length=26, default=new_id, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="devices")
    name = models.CharField(max_length=64)
    model = models.CharField(max_length=32, blank=True)
    agent_version = models.CharField(max_length=32, blank=True)
    secret_hash = models.CharField(max_length=64)
    pair_ip = models.CharField(max_length=45, blank=True)
    added_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    # Maintained by the MQTT worker (apps.mqttbridge):
    online = models.BooleanField(default=False)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_status = models.JSONField(null=True, blank=True)  # PROTOCOL.md section 3 data (untrusted)
    last_status_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name", "created_at"]

    def __str__(self):
        return self.name


class PairingClaim(models.Model):
    """Printer-initiated pairing (PROTOCOL.md 1.3). The agent creates it and shows the code; a workspace owner
    attaches it; the agent's next poll receives the device credentials. The claim is kept until the device fetches
    its first token, so a poll whose answer was lost can be repeated (it gets a fresh secret)."""

    id = models.CharField(primary_key=True, max_length=26, default=new_id, editable=False)
    code_hash = models.CharField(max_length=64, unique=True)   # sha256 of normalize_code(code)
    secret_hash = models.CharField(max_length=64)              # sha256 of claim_secret (agent's poll credential)
    name = models.CharField(max_length=64)
    model = models.CharField(max_length=32, blank=True)
    agent_version = models.CharField(max_length=32, blank=True)
    source_ip = models.CharField(max_length=45, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    # Set when a user attaches the claim to a workspace (device created then, secret_hash empty until polled).
    device = models.OneToOneField(Device, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    attached_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    attached_at = models.DateTimeField(null=True, blank=True)
    # Set when the agent's poll first received the device credentials.
    collected_at = models.DateTimeField(null=True, blank=True)
