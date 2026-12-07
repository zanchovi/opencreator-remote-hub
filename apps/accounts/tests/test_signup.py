import pytest
from django.urls import reverse

from apps.accounts.models import SiteInvite, User
from apps.accounts.services import consume_site_invite, create_site_invite, peek_site_invite
from apps.accounts.tests.fixtures import PASSWORD
from apps.workspaces.models import Membership, Role, Workspace
from apps.workspaces.services import create_workspace, invite_member

SIGNUP = reverse("accounts:signup")
pytestmark = pytest.mark.django_db


def form(email="new@example.com", **extra):
    return {"email": email, "display_name": "", "password1": PASSWORD, "password2": PASSWORD, **extra}


@pytest.fixture
def open_reg(settings):
    settings.REGISTRATION = "open"


# --- Registration modes ------------------------------------------------------------------------


def test_closed_mode_shows_closed_page_and_creates_nothing(client, settings):
    settings.REGISTRATION = "closed"
    assert b"Sign-up is closed" in client.get(SIGNUP).content
    r = client.post(SIGNUP, form())
    assert b"Sign-up is closed" in r.content
    assert not User.objects.filter(email="new@example.com").exists()


def test_closed_mode_ignores_invites(client, settings, alice):
    settings.REGISTRATION = "closed"
    token, _ = create_site_invite(alice)
    r = client.post(reverse("accounts:invite", args=[token]), form())
    assert b"Sign-up is closed" in r.content
    assert not User.objects.filter(email="new@example.com").exists()


def test_open_mode_creates_user_personal_workspace_and_logs_in(client, open_reg):
    r = client.post(SIGNUP, form("New@Example.com", display_name="Newt"))
    assert r.status_code == 302 and r["Location"] == reverse("dashboard:home")
    user = User.objects.get(email="new@example.com")  # lowercased
    assert client.session["_auth_user_id"] == user.pk
    ws = Workspace.objects.get(created_by=user, is_personal=True)
    assert ws.name == "Newt's printers"
    assert Membership.objects.get(workspace=ws, user=user).role == Role.OWNER


def test_invite_mode_without_invite_is_refused(client, settings):
    settings.REGISTRATION = "invite"
    assert b"Sign-up is by invite" in client.get(SIGNUP).content
    client.post(SIGNUP, form())
    assert not User.objects.filter(email="new@example.com").exists()


def test_invite_mode_with_bad_token_says_invite_is_gone(client, settings):
    settings.REGISTRATION = "invite"
    r = client.get(SIGNUP + "?invite=nope")
    assert b"work any more" in r.content


@pytest.mark.parametrize("via", ["query", "path"])
def test_invite_mode_with_site_invite(client, settings, alice, via):
    settings.REGISTRATION = "invite"
    token, invite = create_site_invite(alice)
    url = SIGNUP + f"?invite={token}" if via == "query" else reverse("accounts:invite", args=[token])
    assert client.get(url).status_code == 200
    r = client.post(url, form())
    assert r.status_code == 302
    user = User.objects.get(email="new@example.com")
    invite.refresh_from_db()
    assert invite.used_at is not None and invite.used_by == user


def test_site_invite_works_only_once(client, settings, alice):
    settings.REGISTRATION = "invite"
    token, _ = create_site_invite(alice)
    client.post(SIGNUP + f"?invite={token}", form("one@example.com"))
    client.logout()
    r = client.post(SIGNUP + f"?invite={token}", form("two@example.com"))
    assert b"work any more" in r.content
    assert not User.objects.filter(email="two@example.com").exists()


def test_consume_site_invite_is_single_use_and_checks_email_and_expiry(alice):
    token, inv = create_site_invite(alice, email="Only@Example.com")
    assert consume_site_invite(token, "other@example.com") is None
    assert consume_site_invite(token, "only@example.com").pk == inv.pk
    assert consume_site_invite(token, "only@example.com") is None
    token2, inv2 = create_site_invite(alice, days=-1)
    assert peek_site_invite(token2) is None
    assert consume_site_invite(token2, "x@example.com") is None


def test_email_limited_invite_rejects_other_email(client, settings, alice):
    settings.REGISTRATION = "invite"
    token, invite = create_site_invite(alice, email="only@example.com")
    r = client.post(SIGNUP + f"?invite={token}", form("other@example.com"))
    assert b"Use the email address your invite was sent to" in r.content
    assert not User.objects.filter(email="other@example.com").exists()
    invite.refresh_from_db()
    assert invite.used_at is None
    assert client.post(SIGNUP + f"?invite={token}", form("ONLY@example.com")).status_code == 302


def test_invite_mode_accepts_workspace_invite_for_same_email(client, settings, alice, revoked,
                                                              django_capture_on_commit_callbacks):
    settings.REGISTRATION = "invite"
    ws = create_workspace(alice, "Garage")
    token, _ = invite_member(ws, "friend@example.com", Role.OPERATOR, alice)
    url = SIGNUP + f"?winvite={token}"
    assert b"invited you to share" not in client.get(url).content  # no workspace name or inviter leaked
    r = client.post(url, form("someone@example.com"))
    assert b"Use the email address your invite was sent to" in r.content
    with django_capture_on_commit_callbacks(execute=True):
        r = client.post(url, form("friend@example.com"))
    assert r.status_code == 302
    friend = User.objects.get(email="friend@example.com")
    assert Membership.objects.get(workspace=ws, user=friend).role == Role.OPERATOR
    assert client.session["workspace_id"] == ws.pk
    assert Workspace.objects.filter(created_by=friend, is_personal=True).exists()
    assert [friend.pk] in revoked["users"]


def test_used_workspace_invite_no_longer_opens_signup(client, settings, alice, make_user):
    settings.REGISTRATION = "invite"
    ws = create_workspace(alice, "Garage")
    token, _ = invite_member(ws, "friend@example.com", Role.VIEWER, alice)
    client.post(SIGNUP + f"?winvite={token}", form("friend@example.com"))
    client.logout()
    r = client.post(SIGNUP + f"?winvite={token}", form("friend2@example.com"))
    assert b"work any more" in r.content


# --- Non-enumeration ---------------------------------------------------------------------------


def test_existing_email_gets_same_page_and_is_untouched(client, settings, alice, sent):
    settings.REGISTRATION = "open"
    settings.EMAIL_ENABLED = True
    settings.REQUIRE_EMAIL_VERIFICATION = True
    new = client.post(SIGNUP, form("brand-new@example.com"))
    existing = client.post(SIGNUP, form("ALICE@example.com", display_name="Evil"))
    assert new.status_code == existing.status_code == 200
    assert new.templates[0].name == existing.templates[0].name == "accounts/signup_done.html"
    assert b"Check your email" in existing.content
    alice.refresh_from_db()
    assert alice.display_name == "Alice" and alice.check_password(PASSWORD)
    assert "_auth_user_id" not in client.session
    templates = [t for _, t, _ in sent]
    assert "email/accounts_signup_existing" in templates and "email/accounts_verify" in templates


def test_existing_email_with_smtp_off_sends_nothing(client, settings, alice, sent):
    settings.REGISTRATION = "open"
    settings.EMAIL_ENABLED = False
    r = client.post(SIGNUP, form("alice@example.com"))
    assert r.status_code == 200 and b"sign in" in r.content
    assert sent == []
    assert User.objects.filter(email="alice@example.com").count() == 1


def test_existing_email_does_not_consume_invite(client, settings, alice):
    settings.REGISTRATION = "invite"
    token, invite = create_site_invite(alice)
    client.post(SIGNUP + f"?invite={token}", form("alice@example.com"))
    invite.refresh_from_db()
    assert invite.used_at is None


# --- Validation and limits -------------------------------------------------------------------


def test_weak_and_mismatched_passwords_rejected(client, open_reg):
    r = client.post(SIGNUP, form(password1="short", password2="short"))
    assert b"too short" in r.content
    r = client.post(SIGNUP, form(password2="something else entirely"))
    assert b"don&#x27;t match" in r.content
    assert not User.objects.exists()


def test_signup_rate_limited_per_ip(client, open_reg):
    for i in range(5):
        client.post(SIGNUP, form(password1="x", password2="x"))
    r = client.post(SIGNUP, form())
    assert r.status_code == 429
    assert not User.objects.filter(email="new@example.com").exists()


def test_signed_in_user_is_sent_home(client, open_reg, alice):
    client.force_login(alice)
    assert client.get(SIGNUP)["Location"] == reverse("dashboard:home")


def test_site_invite_cli(alice, capsys):
    from django.core.management import call_command

    call_command("create_invite", "--email", "x@example.com", "--days", "3")
    out = capsys.readouterr().out
    assert "/accounts/invite/" in out
    inv = SiteInvite.objects.get()
    assert inv.email == "x@example.com"
