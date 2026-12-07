"""PROTOCOL.md 1.5. Owned by the printers ticket; called by workspaces, staff and accounts.

The broker calls happen when these functions run. Tokens read session_version before memberships, so a
revocation run before the surrounding transaction commits and one run after it are both safe; callers should
prefer after-commit, so a rolled-back change doesn't leave a ban behind.

Pass one `broker` through a chain of calls: after its first connection failure it only queues bans, so a
broker outage costs one timeout, not one per call."""
import logging

from django.conf import settings
from django.db import transaction
from django.db.models import F

from apps.core.audit import audit
from apps.printers import acl
from apps.printers.broker_admin import get_broker_admin

log = logging.getLogger(__name__)


def _workspace_members(workspace_id) -> list:
    from apps.accounts.models import User

    return list(User.objects.filter(memberships__workspace_id=workspace_id).distinct())


def revoke_device(device, broker=None, revoke_members: bool = True) -> None:
    """Delete the device (so /devices/token returns 401), then ban clientid dev-<id> and username <id> for
    DEVICE_MQTT_TTL_S and kick it. Also revokes MQTT access of every member of its workspace (their tokens list it),
    unless revoke_members is False (the caller does it once). `broker` is shared across a chain of calls."""
    from apps.printers.models import Device

    device_id, workspace_id = device.id, device.workspace_id
    members = _workspace_members(workspace_id) if revoke_members else []
    Device.objects.filter(pk=device_id).delete()
    audit("device.revoked", device=device_id, workspace=workspace_id)
    username, clientid = acl.device_identity(device_id)
    if broker is None:
        broker = get_broker_admin()
    broker.ban("clientid", clientid, settings.DEVICE_MQTT_TTL_S, "device removed")
    broker.ban("username", username, settings.DEVICE_MQTT_TTL_S, "device removed")
    broker.kick(clientid)
    if revoke_members:
        revoke_user_mqtt(members, broker)


def _bump(user_id) -> int:
    """Atomically bump session_version; returns the old value. The UPDATE takes the row's write lock, so the
    read-back inside the same transaction sees our own increment and nobody else's."""
    from apps.accounts.models import User

    with transaction.atomic():
        if User.objects.filter(pk=user_id).update(session_version=F("session_version") + 1) != 1:
            return 0
        new = User.objects.values_list("session_version", flat=True).get(pk=user_id)
    return new - 1


def revoke_user_mqtt(users, broker=None) -> None:
    """For each user: bump session_version, ban username u-<uid>-<old sv> for USER_MQTT_TTL_S, kick it.
    Call on: password change, log out everywhere, deactivation, membership added/removed/role changed,
    device added/removed in one of their workspaces. Never raises (broker failures are retried).

    `users` may hold User instances or user ids. Instances get the new session_version, so a later save() by
    the caller doesn't write the old one back. `broker` is shared across a chain of calls."""
    seen = set()
    for u in users:
        uid = getattr(u, "pk", u)
        if uid in seen:
            continue
        seen.add(uid)
        old = _bump(uid)
        if not old:
            continue  # user deleted meanwhile
        if hasattr(u, "session_version"):
            u.session_version = old + 1
        audit("user.mqtt_revoked", user=uid, session_version=old + 1)
        if broker is None:
            broker = get_broker_admin()
        username, _ = acl.user_identity(uid, old)
        broker.ban("username", username, settings.USER_MQTT_TTL_S, "access changed")
        broker.kick_username(username)
