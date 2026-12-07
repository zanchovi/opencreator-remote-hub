"""Workspace and membership changes. Views call these after require_role(); the owner checks here are a second
line of defence. Every change to who can see or command a printer revokes the affected users' MQTT tokens
(PROTOCOL.md 1.2, 1.5) after the change commits, so a token minted in between can't carry the old access."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from apps.core import email as core_email
from apps.core import ratelimit
from apps.core.audit import audit
from apps.core.ids import random_token, sha256_hex
from apps.printers import revocation
from apps.workspaces.models import ROLE_RANK, Membership, Role, Workspace, WorkspaceInvite

INVITE_DAYS = 7
NAME_MAX = 80
EMAIL_TEXT_MAX = 40  # workspace and inviter names quoted in an invite email
HOUR, DAY = 3600, 86400
# (counter, limit, window). Every attempt that passes validation counts, refused ones included.
INVITE_LIMITS_SENDER = (("user_hour", 10, HOUR), ("user_day", 30, DAY))
INVITE_LIMIT_WORKSPACE = 30  # per day
INVITE_LIMIT_RECIPIENT = 3  # per day, per email address
INVITE_LIMIT_NEW_ACCOUNT = 5  # per day, per sender: invites to an address with no account yet
INVITE_RATE_LIMITED = "You've sent a lot of invites today. Try again tomorrow."

logger = logging.getLogger(__name__)


class WorkspaceError(Exception):
    """A refused change. str(e) is a short sentence safe to show the user."""


def _revoke_after_commit(users, broker=None) -> None:
    users = [u for u in users if u is not None]
    if users:
        transaction.on_commit(lambda: revocation.revoke_user_mqtt(users, broker))


def _require_owner(ws: Workspace, user) -> Membership:
    m = Membership.objects.filter(workspace=ws, user=user).first()
    if m is None or m.role != Role.OWNER:
        raise WorkspaceError("Only an owner of this workspace can do that.")
    return m


def _clean_name(name: str) -> str:
    name = " ".join((name or "").split())
    if not name:
        raise WorkspaceError("Give the workspace a name.")
    if len(name) > NAME_MAX:
        raise WorkspaceError(f"Keep the name to {NAME_MAX} characters or fewer.")
    return name


def is_own_personal(ws: Workspace, user) -> bool:
    return ws.is_personal and ws.created_by_id == getattr(user, "pk", None)


def personal_workspace(user) -> Workspace | None:
    return Workspace.objects.filter(is_personal=True, created_by=user, memberships__user=user).first()


def ensure_personal(user) -> Workspace:
    """The user's personal workspace, created on first call. Safe to call any number of times, concurrently too:
    the user row is locked while checking. No MQTT revocation: a new workspace has no printers, so the user's
    token ACL does not change."""
    from apps.accounts.models import User

    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.pk).first()
        ws = personal_workspace(user)
        if ws is not None:
            return ws
        base = user.display_name.strip()
        if not base:
            local = user.email.split("@", 1)[0]
            base = local[:1].upper() + local[1:]
        suffix = "'s printers"
        ws = Workspace.objects.create(name=base[: NAME_MAX - len(suffix)] + suffix, is_personal=True, created_by=user)
        Membership.objects.create(workspace=ws, user=user, role=Role.OWNER)
    audit("workspace_personal_created", workspace=ws.pk, user=user.pk)
    return ws


def create_workspace(user, name: str) -> Workspace:
    """A shared workspace with `user` as its only owner. No revocation: it has no printers yet."""
    name = _clean_name(name)
    owned = Workspace.objects.filter(created_by=user, is_personal=False).count()
    if owned >= settings.MAX_WORKSPACES_PER_USER:
        raise WorkspaceError(f"You can create up to {settings.MAX_WORKSPACES_PER_USER} workspaces. Delete one you no longer use.")
    if not ratelimit.hit(f"ws:create:{user.pk}", 3, 86400):
        raise WorkspaceError("You've created several workspaces today. Try again tomorrow.")
    with transaction.atomic():
        ws = Workspace.objects.create(name=name, is_personal=False, created_by=user)
        Membership.objects.create(workspace=ws, user=user, role=Role.OWNER)
    audit("workspace_created", workspace=ws.pk, user=user.pk)
    return ws


def rename(ws: Workspace, name: str, by) -> Workspace:
    _require_owner(ws, by)
    ws.name = _clean_name(name)
    ws.save(update_fields=["name"])
    audit("workspace_renamed", workspace=ws.pk, user=by.pk)
    return ws


def delete_workspace(ws: Workspace, by) -> None:
    """Unpair and revoke every printer first (PROTOCOL.md 1.5), then delete the workspace with its files and jobs.
    Devices share one broker client (an EMQX outage costs one timeout, not one per device) and the members are
    revoked once, at the end, for the lost membership."""
    _require_owner(ws, by)
    if ws.is_personal:
        raise WorkspaceError("Your personal workspace can't be deleted.")
    broker = revocation.get_broker_admin()
    for device in list(ws.devices.all()):
        revocation.revoke_device(device, broker, revoke_members=False)
    # Stored objects aren't removed by the row cascade; delete them first (a failure leaves an orphan, never a
    # row pointing at a missing object).
    from apps.files.storage import get_storage

    storage = get_storage()
    for key in list(ws.files.values_list("storage_key", flat=True)):
        try:
            storage.delete(key)
        except Exception:
            logger.exception("could not delete stored file of workspace %s", ws.pk)
    with transaction.atomic():
        members = [m.user for m in Membership.objects.select_related("user").filter(workspace=ws)]
        ws_id = ws.pk
        ws.delete()
        _revoke_after_commit(members, broker)
    audit("workspace_deleted", workspace=ws_id, user=by.pk)


# --- Invites ----------------------------------------------------------------------------------


def invite_url(token: str) -> str:
    return f"{settings.SITE_URL}{reverse('workspaces:invite', args=[token])}"


def _email_text(value: str) -> str:
    """Someone else's text quoted in an email: one line, at most EMAIL_TEXT_MAX characters."""
    value = " ".join("".join(c if c.isprintable() else " " for c in (value or "")).split())
    return value if len(value) <= EMAIL_TEXT_MAX else value[: EMAIL_TEXT_MAX - 1].rstrip() + "\u2026"


def _invite_allowed(ws: Workspace, email: str, invited_by) -> str | None:
    """Counts this invite against every limit it falls under; the name of the first one exceeded, else None.
    Stops at the first refusal, so a sender who is over their own limit burns no one else's budget."""
    from apps.accounts.models import User

    sender = invited_by.pk
    checks = [(f"winvite:{name}:{sender}", limit, window, name) for name, limit, window in INVITE_LIMITS_SENDER]
    checks.append((f"winvite:ws_day:{ws.pk}", INVITE_LIMIT_WORKSPACE, DAY, "ws_day"))
    checks.append((f"winvite:to_day:{ratelimit.hash_value(email)}", INVITE_LIMIT_RECIPIENT, DAY, "to_day"))
    if not User.objects.filter(email__iexact=email).exists():
        checks.append((f"winvite:new_day:{sender}", INVITE_LIMIT_NEW_ACCOUNT, DAY, "new_day"))
        # Hub-wide cap: bounds invite-chain growth (each new account could otherwise invite 5 more per day).
        checks.append(("winvite:new_day:hub", settings.MAX_NEW_ACCOUNT_INVITES_PER_DAY, DAY, "new_day_hub"))
    for key, limit, window, name in checks:
        if not ratelimit.hit(key, limit, window):
            return name
    return None


def invite_member(ws: Workspace, email: str, role: str, invited_by) -> tuple[str, WorkspaceInvite]:
    """A 7-day invite for `email`. Replaces any pending invite for the same address. The link is emailed when SMTP
    is on; the caller always shows it too, so it can be copied. Rate limited per sender, workspace and recipient,
    since an invite sends mail to any address and, with REGISTRATION=invite, opens sign-up."""
    _require_owner(ws, invited_by)
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        raise WorkspaceError("Enter a valid email address.")
    if role not in ROLE_RANK:
        raise WorkspaceError("Choose a role.")
    if Membership.objects.filter(workspace=ws, user__email=email).exists():
        raise WorkspaceError("That person is already a member of this workspace.")
    refused = _invite_allowed(ws, email, invited_by)
    if refused:
        audit("invite_rate_limited", workspace=ws.pk, user=invited_by.pk, limit=refused,
              to=ratelimit.hash_value(email)[:12])
        raise WorkspaceError(INVITE_RATE_LIMITED)
    token = random_token()
    with transaction.atomic():
        WorkspaceInvite.objects.filter(workspace=ws, email=email, accepted_at__isnull=True).delete()
        invite = WorkspaceInvite.objects.create(
            workspace=ws,
            email=email,
            role=role,
            token_hash=sha256_hex(token),
            invited_by=invited_by,
            expires_at=timezone.now() + timedelta(days=INVITE_DAYS),
        )
    if settings.EMAIL_ENABLED:
        # Names are the inviter's own text: quoted, clamped, and kept out of the subject.
        core_email.send_templated(
            [email],
            "email/workspaces_invite",
            {
                "workspace_name": _email_text(ws.name),
                "inviter": _email_text(invited_by.label),
                "role": invite.get_role_display(),
                "invite_url": invite_url(token),
                "days": INVITE_DAYS,
            },
        )
    audit("workspace_invite_created", workspace=ws.pk, invite=invite.pk, role=role, user=invited_by.pk)
    return token, invite


def pending_invite(token: str) -> WorkspaceInvite | None:
    """The invite for this token if it can still be accepted (whoever is asking)."""
    if not token:
        return None
    return (
        WorkspaceInvite.objects.select_related("workspace", "invited_by")
        .filter(token_hash=sha256_hex(token), accepted_at__isnull=True, expires_at__gt=timezone.now())
        .first()
    )


def revoke_invite(ws: Workspace, invite_id: str, by) -> None:
    _require_owner(ws, by)
    deleted, _ = WorkspaceInvite.objects.filter(workspace=ws, pk=invite_id, accepted_at__isnull=True).delete()
    if not deleted:
        raise WorkspaceError("That invite was already used or removed.")
    audit("workspace_invite_revoked", workspace=ws.pk, invite=invite_id, user=by.pk)


def _require_verified(user) -> None:
    from apps.accounts.services import needs_verification

    if needs_verification(user):
        raise WorkspaceError("Confirm your email address first, then open the invite link again.")


def accept_invite(token: str, user) -> Membership:
    """Join the workspace. The invite must be pending and addressed to the user's email (any case), and when the
    hub requires verified emails, the user's must be verified: that is what proves the invite reached them. An
    invite never lowers an existing role, so it can't demote the last owner."""
    _require_verified(user)
    invite = pending_invite(token)
    if invite is None:
        raise WorkspaceError("This invite link has expired or was already used. Ask for a new one.")
    return _accept(invite, user)


def accept_invite_by_id(invite_id: str, user) -> Membership:
    """accept_invite for an invite named by id, for a sign-up whose accept waited for email verification. The id
    must come from somewhere only we write (a signed link, the session): an id is not a secret."""
    _require_verified(user)
    invite = (
        WorkspaceInvite.objects.select_related("workspace")
        .filter(pk=invite_id, accepted_at__isnull=True, expires_at__gt=timezone.now())
        .first()
    ) if invite_id else None
    if invite is None:
        raise WorkspaceError("This invite link has expired or was already used. Ask for a new one.")
    return _accept(invite, user)


def _accept(invite: WorkspaceInvite, user) -> Membership:
    if invite.email.lower() != user.email.lower():
        raise WorkspaceError("This invite was sent to a different email address. Sign in with that address to accept it.")
    with transaction.atomic():
        claimed = WorkspaceInvite.objects.filter(
            pk=invite.pk, accepted_at__isnull=True, expires_at__gt=timezone.now()
        ).update(accepted_at=timezone.now(), accepted_by=user)
        if claimed != 1:
            raise WorkspaceError("This invite link has expired or was already used. Ask for a new one.")
        m = Membership.objects.select_for_update().filter(workspace_id=invite.workspace_id, user=user).first()
        changed = True
        if m is None:
            try:
                with transaction.atomic():
                    m = Membership.objects.create(workspace_id=invite.workspace_id, user=user, role=invite.role)
            except IntegrityError:  # joined concurrently by another path
                m = Membership.objects.select_for_update().get(workspace_id=invite.workspace_id, user=user)
                changed = False
        else:
            changed = False
        if not changed and ROLE_RANK[invite.role] > ROLE_RANK[m.role]:
            m.role = invite.role
            m.save(update_fields=["role"])
            changed = True
        if changed:
            _revoke_after_commit([user])
    audit("workspace_invite_accepted", workspace=invite.workspace_id, invite=invite.pk, role=m.role, user=user.pk)
    return Membership.objects.select_related("workspace").get(pk=m.pk)


# --- Members ----------------------------------------------------------------------------------


def _locked_member(ws: Workspace, membership_id) -> Membership:
    m = Membership.objects.select_for_update().select_related("user").filter(workspace=ws, pk=membership_id).first()
    if m is None:
        raise WorkspaceError("That person isn't a member of this workspace any more.")
    return m


def _other_owner_count(ws: Workspace, m: Membership) -> int:
    # Locks every owner row, so two owners demoting each other at once can't both succeed.
    owners = list(Membership.objects.select_for_update().filter(workspace=ws, role=Role.OWNER).exclude(pk=m.pk))
    return len(owners)


def change_role(ws: Workspace, membership_id, role: str, by) -> Membership:
    if role not in ROLE_RANK:
        raise WorkspaceError("Choose a role.")
    with transaction.atomic():
        _require_owner(ws, by)
        m = _locked_member(ws, membership_id)
        if m.role == role:
            return m
        if m.role == Role.OWNER:
            if is_own_personal(ws, m.user):
                raise WorkspaceError("The person whose personal workspace this is always stays an owner.")
            if _other_owner_count(ws, m) == 0:
                raise WorkspaceError("A workspace needs at least one owner. Make someone else an owner first.")
        old = m.role
        m.role = role
        m.save(update_fields=["role"])
        _revoke_after_commit([m.user])
    audit("workspace_role_changed", workspace=ws.pk, member=m.user_id, old=old, new=role, user=by.pk)
    return m


def _remove(ws: Workspace, m: Membership) -> None:
    if is_own_personal(ws, m.user):
        raise WorkspaceError("You can't leave your personal workspace.")
    if m.role == Role.OWNER and _other_owner_count(ws, m) == 0:
        raise WorkspaceError("A workspace needs at least one owner. Make someone else an owner first.")
    m.delete()
    _revoke_after_commit([m.user])


def remove_member(ws: Workspace, membership_id, by) -> None:
    with transaction.atomic():
        _require_owner(ws, by)
        m = _locked_member(ws, membership_id)
        if is_own_personal(ws, m.user):
            raise WorkspaceError("This is their personal workspace, so they can't be removed.")
        member_id = m.user_id
        _remove(ws, m)
    audit("workspace_member_removed", workspace=ws.pk, member=member_id, user=by.pk)


def leave_workspace(ws: Workspace, user) -> None:
    with transaction.atomic():
        m = Membership.objects.select_for_update().select_related("user").filter(workspace=ws, user=user).first()
        if m is None:
            raise WorkspaceError("You aren't a member of this workspace.")
        _remove(ws, m)
    audit("workspace_left", workspace=ws.pk, user=user.pk)
