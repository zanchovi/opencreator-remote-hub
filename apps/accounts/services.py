"""Account helpers: site invites, email verification links, and ending a user's sessions."""

from datetime import timedelta

from django.conf import settings
from django.contrib.sessions.models import Session
from django.core import signing
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import SiteInvite, User
from apps.core import email as core_email
from apps.core.audit import audit
from apps.core.ids import random_token, sha256_hex

VERIFY_SALT = "accounts.verify"
VERIFY_MAX_AGE = 3 * 86400


# --- Site invites (REGISTRATION=invite) ------------------------------------------------------


def create_site_invite(created_by, email=None, days=7) -> tuple[str, SiteInvite]:
    """A single-use sign-up invite. Only sha256(token) is stored; the token is returned once."""
    token = random_token()
    invite = SiteInvite.objects.create(
        token_hash=sha256_hex(token),
        email=(email or "").strip().lower(),
        created_by=created_by,
        expires_at=timezone.now() + timedelta(days=days),
    )
    audit("site_invite_created", invite=invite.pk, by=getattr(created_by, "pk", "cli"), days=days,
          limited=int(bool(invite.email)))
    return token, invite


def _usable_invites(token: str):
    return SiteInvite.objects.filter(token_hash=sha256_hex(token or ""), used_at__isnull=True, expires_at__gt=timezone.now())


def peek_site_invite(token: str) -> SiteInvite | None:
    """The invite if it could still be used (any email); does not consume it."""
    if not token:
        return None
    return _usable_invites(token).first()


def consume_site_invite(token: str, email: str) -> SiteInvite | None:
    """Mark the invite used if it is unused, unexpired and (when limited to an email) for `email`.
    One conditional UPDATE, so two sign-ups racing on one invite can't both win."""
    if not token:
        return None
    email = (email or "").strip().lower()
    qs = _usable_invites(token).filter(Q(email="") | Q(email=email))
    now = timezone.now()
    if qs.update(used_at=now) != 1:
        return None
    return SiteInvite.objects.get(token_hash=sha256_hex(token))


def invite_url(token: str) -> str:
    return f"{settings.SITE_URL}{reverse('accounts:invite', args=[token])}"


# --- Email verification ---------------------------------------------------------------------


def _email_tag(email: str) -> str:
    # Ties the link to the current address without putting the address in the URL.
    return sha256_hex(email.lower())[:16]


def make_verify_token(user: User, invite_id: str | None = None) -> str:
    """Signed `pk:tag`, plus `:invite_id` when the user signed up through a workspace invite that waits for this
    verification. The id is not a secret (the payload is signed, not encrypted); the signature is what makes it
    trustworthy, and the invite's own token never goes into this link."""
    value = f"{user.pk}:{_email_tag(user.email)}"
    if invite_id:
        value += f":{invite_id}"
    return signing.TimestampSigner(salt=VERIFY_SALT).sign(value)


def read_verify_token(token: str) -> tuple[User | None, str]:
    """(user, deferred workspace invite id or ""): the user the link was made for, if it is genuine, under 3 days
    old and the email is unchanged."""
    try:
        value = signing.TimestampSigner(salt=VERIFY_SALT).unsign(token, max_age=VERIFY_MAX_AGE)
    except signing.BadSignature:  # includes SignatureExpired
        return None, ""
    pk, tag, invite_id = (value.split(":", 2) + ["", ""])[:3]
    user = User.objects.filter(pk=pk, is_active=True).first()
    if user is None or tag != _email_tag(user.email):
        return None, ""
    return user, invite_id


def check_verify_token(token: str) -> User | None:
    return read_verify_token(token)[0]


def verify_url(user: User, invite_id: str | None = None) -> str:
    return f"{settings.SITE_URL}{reverse('accounts:verify', args=[make_verify_token(user, invite_id)])}"


def send_verification(user: User, invite_id: str | None = None) -> bool:
    if not settings.EMAIL_ENABLED:
        return False
    return core_email.send_templated(
        [user.email], "email/accounts_verify",
        {"name": user.label, "verify_url": verify_url(user, invite_id), "days": 3},
    )


def verification_required() -> bool:
    """Only enforced when the hub can actually send the email (otherwise nobody could ever log in)."""
    return bool(settings.REQUIRE_EMAIL_VERIFICATION and settings.EMAIL_ENABLED)


def needs_verification(user: User) -> bool:
    return verification_required() and user.email_verified_at is None


# --- Sessions ---------------------------------------------------------------------------------


def end_sessions(user: User, keep: str | None = None) -> int:
    """Delete every unexpired Django session that belongs to `user` except the one keyed `keep`.

    The session table holds no user column, so this decodes each live row. That is a full scan, which is fine
    at the scale of a self-hosted hub and needs no extra table or migration (a per-user list would). A request
    still in flight on a deleted session can't bring it back: the db backend saves with force_update, which
    fails on a missing row."""
    uid = str(user.pk)
    doomed = []
    for s in Session.objects.filter(expire_date__gt=timezone.now()).iterator(chunk_size=500):
        if s.session_key == keep:
            continue
        try:
            data = s.get_decoded()
        except Exception:  # noqa: BLE001 - a corrupt row is not ours to judge
            continue
        if str(data.get("_auth_user_id", "")) == uid:
            doomed.append(s.session_key)
    if doomed:
        Session.objects.filter(session_key__in=doomed).delete()
    return len(doomed)
