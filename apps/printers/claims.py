"""Printer-initiated pairing (PROTOCOL.md 1.3). Owned by the printers ticket; the dashboard's Add-printer page
calls find_claim and attach_claim."""
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from apps.core.audit import audit
from apps.core.ids import CODE_ALPHABET, normalize_code, sha256_hex

PURGE_GRACE = timedelta(hours=1)
# Polls of an attached claim keep working this long after expires_at: a user may attach it in the last second, and
# the agent's last poll before it opens a new code must still collect the device.
ATTACHED_POLL_GRACE = timedelta(minutes=5)
# A collected claim answers repeat polls (with a fresh secret) until its device fetches a token, or for this long.
COLLECTED_TTL = PURGE_GRACE
INVALID_CODE = "That code is invalid or has expired."
TOO_MANY_DEVICES = "This workspace already has the maximum number of printers ({limit})."


class ClaimError(Exception):
    """User-facing: wrong/expired code or claim already attached (always INVALID_CODE), or the workspace is full."""


def code_hash(code: str) -> str:
    return sha256_hex(normalize_code(code))


def find_claim(code: str):
    """The open (unexpired, unattached) PairingClaim for a code typed by a user, or None. Normalizes the code."""
    from apps.printers.models import PairingClaim

    norm = normalize_code(code or "")
    if len(norm) != 8 or any(ch not in CODE_ALPHABET for ch in norm):
        return None
    return PairingClaim.objects.filter(
        code_hash=sha256_hex(norm), attached_at__isnull=True, expires_at__gt=timezone.now()
    ).first()


def poll_open(claim, now) -> bool:
    """Whether the agent's poll may still use this claim (PROTOCOL.md 1.3): an open claim until expires_at, an
    attached one until expires_at + ATTACHED_POLL_GRACE, a collected one until collected_at + COLLECTED_TTL."""
    if claim.collected_at is not None:
        return now < claim.collected_at + COLLECTED_TTL
    if claim.device_id is not None:
        return now < claim.expires_at + ATTACHED_POLL_GRACE
    return now < claim.expires_at


def attach_claim(claim, workspace, user):
    """Bind the claim to the workspace (user must be its owner; checked by caller with require_role) and create
    the Device. Atomic (only one attach wins). Revokes MQTT access of the workspace's members so new tokens list
    the device. Returns the Device. Raises ClaimError if the claim expired or was attached meanwhile, or if the
    workspace already has MAX_DEVICES_PER_WORKSPACE devices."""
    from apps.printers.models import Device, PairingClaim
    from apps.printers.revocation import _workspace_members, revoke_user_mqtt
    from apps.workspaces.models import Workspace

    limit = settings.MAX_DEVICES_PER_WORKSPACE
    with transaction.atomic():
        # Count under the workspace row lock so two concurrent attaches cannot both take the last slot. SQLite has
        # no row locks but runs transactions serializably: a racing writer fails instead of overshooting.
        if connection.features.has_select_for_update:
            list(Workspace.objects.select_for_update().filter(pk=workspace.pk).values_list("pk", flat=True))
        if Device.objects.filter(workspace_id=workspace.pk).count() >= limit:
            raise ClaimError(TOO_MANY_DEVICES.format(limit=limit))
        now = timezone.now()
        device = Device.objects.create(
            workspace=workspace, name=claim.name, model=claim.model, agent_version=claim.agent_version,
            secret_hash="", pair_ip=claim.source_ip, added_by=user,
        )
        # The conditional UPDATE is the arbiter: a concurrent attach blocks on the row lock and then matches
        # nothing, and its device is rolled back with this transaction.
        won = PairingClaim.objects.filter(pk=claim.pk, attached_at__isnull=True, expires_at__gt=now).update(
            attached_at=now, attached_by=user, device=device
        )
        if won != 1:
            raise ClaimError(INVALID_CODE)  # leaving the atomic block by exception rolls the device back
        audit("device.added", device=device.id, workspace=workspace.id, user=user.pk, claim=claim.pk)
    revoke_user_mqtt(_workspace_members(workspace.id))
    return device


def purge_expired() -> int:
    """Delete claims no poll can use any more. Returns the number of claims deleted. The MQTT worker calls this
    periodically.

    - Open, and attached but never collected, claims an hour after expires_at, together with an attached one's
      device (it never got a secret, so it never connected).
    - Collected claims an hour after collection. A device that never fetched a token by then is revoked (deleted,
      banned, its workspace's members' MQTT access renewed); a device that did keeps going (its first token should
      already have deleted the claim).

    Every case is past poll_open()'s window, and attach only works before expires_at, so nothing here can race a
    successful poll or attach."""
    from apps.printers.models import Device, PairingClaim
    from apps.printers.revocation import revoke_device

    cutoff = timezone.now() - PURGE_GRACE
    total = 0
    uncollected = PairingClaim.objects.filter(collected_at__isnull=True, expires_at__lt=cutoff)
    ghost_ids = list(uncollected.filter(device__isnull=False, device__secret_hash="").values_list("device_id", flat=True))
    if ghost_ids:
        total += uncollected.filter(device_id__in=ghost_ids).count()
        Device.objects.filter(pk__in=ghost_ids, secret_hash="").delete()  # cascades to their claims
    total += uncollected.delete()[1].get(PairingClaim._meta.label, 0)

    collected = PairingClaim.objects.filter(collected_at__lt=cutoff)
    unused = list(Device.objects.filter(pk__in=collected.values("device_id"), last_seen_at__isnull=True))
    for device in unused:  # rare (an agent that vanished mid-pairing), so no broker sharing across calls
        total += collected.filter(device_id=device.pk).count()
        revoke_device(device)  # deleting the device cascades to its claim
        audit("device.pairing_abandoned", device=device.id, workspace=device.workspace_id)
    total += collected.delete()[1].get(PairingClaim._meta.label, 0)
    return total
