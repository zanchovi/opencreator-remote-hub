"""Deferred workspace-invite accept until the email is verified (finding 2) and the per-user throttles on
"sign out everywhere" and password change (finding 4)."""

from unittest import mock

import pytest
from django.core import signing
from django.test import Client
from django.urls import reverse

from apps.accounts import services as account_services
from apps.accounts.models import User
from apps.accounts.tests.fixtures import PASSWORD
from apps.accounts.views import PENDING_WINVITE
from apps.workspaces import services as ws_services
from apps.workspaces.models import Membership, Role, WorkspaceInvite

pytestmark = pytest.mark.django_db
SIGNUP = reverse("accounts:signup")
HOUR = 3600


def form(email="friend@example.com"):
    return {"email": email, "display_name": "", "password1": PASSWORD, "password2": PASSWORD}


def path(url):
    return url.removeprefix("http://localhost:8000")


@pytest.fixture
def verify_on(settings):
    settings.EMAIL_ENABLED = True
    settings.REQUIRE_EMAIL_VERIFICATION = True
    settings.REGISTRATION = "invite"


@pytest.fixture
def garage(alice):
    return ws_services.create_workspace(alice, "Garage")


def sign_up_through_invite(client, garage, alice, sent):
    token, invite = ws_services.invite_member(garage, "friend@example.com", Role.OPERATOR, alice)
    sent.clear()
    r = client.post(SIGNUP + f"?winvite={token}", form())
    assert r.status_code == 200 and b"Check your email" in r.content
    return token, invite


# --- Deferred accept ------------------------------------------------------------------------------


def test_invite_signup_defers_accept_until_verified(client, verify_on, garage, alice, sent, audits, revoked,
                                                    django_capture_on_commit_callbacks):
    token, invite = sign_up_through_invite(client, garage, alice, sent)
    friend = User.objects.get(email="friend@example.com")
    assert "_auth_user_id" not in client.session
    assert not Membership.objects.filter(workspace=garage, user=friend).exists()
    invite.refresh_from_db()
    assert invite.accepted_at is None  # still pending, waiting on the email
    assert client.session[PENDING_WINVITE] == invite.pk
    assert ("signup", {"user": friend.pk, "mode": "invite", "workspace_invite": 0, "invite_deferred": 1,
                       "ip": mock.ANY}) in audits
    (to, template, ctx), = sent
    assert to == ["friend@example.com"] and template == "email/accounts_verify"
    assert token not in ctx["verify_url"]  # the invite's own secret never rides in this link

    # The account can't be used, and the invite can't be accepted, before verifying.
    assert client.post(reverse("accounts:login"), {"username": friend.email, "password": PASSWORD})["Location"] \
        == reverse("accounts:verify_pending")
    with pytest.raises(ws_services.WorkspaceError, match="Confirm your email"):
        ws_services.accept_invite(token, friend)

    with django_capture_on_commit_callbacks(execute=True):
        r = client.get(path(ctx["verify_url"]), follow=True)
    assert b"You&#x27;ve joined Garage" in r.content
    friend.refresh_from_db()
    assert friend.email_verified_at is not None
    assert Membership.objects.get(workspace=garage, user=friend).role == Role.OPERATOR
    assert [friend.pk] in revoked["users"]
    assert PENDING_WINVITE not in client.session

    r = client.get(path(ctx["verify_url"]), follow=True)  # opening it again is harmless
    assert r.status_code == 200 and b"expired or was cancelled" not in r.content


def test_invite_cancelled_before_verifying(client, verify_on, garage, alice, sent, audits):
    _, invite = sign_up_through_invite(client, garage, alice, sent)
    ws_services.revoke_invite(garage, invite.pk, alice)
    r = client.get(path(sent[0][2]["verify_url"]), follow=True)
    friend = User.objects.get(email="friend@example.com")
    assert friend.email_verified_at is not None  # the email is still confirmed
    assert not Membership.objects.filter(workspace=garage, user=friend).exists()
    assert b"Your workspace invite has expired or was cancelled" in r.content
    assert "workspace_invite_deferred_failed" in [e for e, _ in audits]


def test_resent_link_still_carries_the_invite(client, verify_on, garage, alice, sent):
    sign_up_through_invite(client, garage, alice, sent)
    sent.clear()
    client.post(reverse("accounts:verify_pending"))
    (_, _, ctx), = sent
    client.get(path(ctx["verify_url"]))
    friend = User.objects.get(email="friend@example.com")
    assert Membership.objects.filter(workspace=garage, user=friend).exists()


def test_plain_verify_link_joins_nothing(client, verify_on, garage, alice, make_user):
    """Only the invite the sign-up came through is accepted, never others addressed to the same email."""
    ws_services.invite_member(garage, "dave@example.com", Role.OWNER, alice)
    dave = make_user("dave@example.com")
    client.get(reverse("accounts:verify", args=[account_services.make_verify_token(dave)]))
    assert not Membership.objects.filter(workspace=garage, user=dave).exists()


def test_invite_id_cannot_be_forged_into_a_link(client, verify_on, garage, alice, make_user):
    _, invite = ws_services.invite_member(garage, "dave@example.com", Role.OWNER, alice)
    mallory = make_user("mallory@example.com")
    pk, tag, ts, sig = account_services.make_verify_token(mallory).split(":")
    tampered = ":".join([pk, tag, invite.pk, ts, sig])  # an invite id spliced into a genuine link
    assert client.get(reverse("accounts:verify", args=[tampered])).status_code == 400
    # A genuine link naming someone else's invite still can't use it: the invite is bound to its email.
    client.get(reverse("accounts:verify", args=[account_services.make_verify_token(mallory, invite.pk)]))
    assert not Membership.objects.filter(workspace=garage, user=mallory).exists()
    invite.refresh_from_db()
    assert invite.accepted_at is None


def test_stale_pending_invite_cleared_on_unverified_login(client, verify_on, garage, alice, make_user, sent):
    sign_up_through_invite(client, garage, alice, sent)
    make_user("other@example.com")
    client.post(reverse("accounts:login"), {"username": "other@example.com", "password": PASSWORD})
    assert PENDING_WINVITE not in client.session


def test_old_two_part_links_still_verify(client, alice):
    token = signing.TimestampSigner(salt="accounts.verify").sign(f"{alice.pk}:{account_services._email_tag(alice.email)}")
    assert account_services.read_verify_token(token) == (alice, "")


def test_without_verification_invite_signup_joins_at_once(client, settings, garage, alice, sent,
                                                          django_capture_on_commit_callbacks):
    settings.EMAIL_ENABLED = False
    settings.REQUIRE_EMAIL_VERIFICATION = False
    settings.REGISTRATION = "invite"
    token, _ = ws_services.invite_member(garage, "friend@example.com", Role.VIEWER, alice)
    with django_capture_on_commit_callbacks(execute=True):
        assert client.post(SIGNUP + f"?winvite={token}", form()).status_code == 302
    assert Membership.objects.filter(workspace=garage, user__email="friend@example.com").exists()


def test_cancelled_invite_refuses_signup_in_invite_mode(client, verify_on, garage, alice, monkeypatch):
    token, invite = ws_services.invite_member(garage, "friend@example.com", Role.VIEWER, alice)
    real = ws_services.pending_invite
    calls = []

    def cancelled_while_form_open(t):
        calls.append(t)
        return real(t) if len(calls) == 1 else None

    monkeypatch.setattr("apps.accounts.views.ws_services.pending_invite", cancelled_while_form_open)
    r = client.post(SIGNUP + f"?winvite={token}", form())
    assert b"work any more" in r.content
    assert not User.objects.filter(email="friend@example.com").exists()


# --- Throttles ------------------------------------------------------------------------------------


def test_logout_everywhere_three_per_hour(client, alice, revoked, audits, clock):
    url = reverse("accounts:logout_everywhere")
    for _ in range(3):
        client.force_login(alice)
        assert client.post(url)["Location"] == reverse("accounts:login")
    other = Client()
    other.force_login(alice)
    client.force_login(alice)
    r = client.post(url)
    assert r["Location"] == reverse("accounts:settings")
    r = client.get(reverse("accounts:settings"))
    assert r.status_code == 200 and b"Wait an hour" in r.content  # still signed in, and told why
    assert other.get(reverse("accounts:settings")).status_code == 200  # nothing was scanned or ended
    assert len(revoked["users"]) == 3
    assert "logout_everywhere_rate_limited" in [e for e, _ in audits]
    clock.advance(HOUR)
    assert client.post(url)["Location"] == reverse("accounts:login")


def test_logout_everywhere_limit_is_per_user(client, alice, bob, clock):
    url = reverse("accounts:logout_everywhere")
    for _ in range(4):
        client.force_login(alice)
        client.post(url)
    client.force_login(bob)
    assert client.post(url)["Location"] == reverse("accounts:login")


def test_password_change_five_per_hour(client, alice, revoked, audits, clock):
    url = reverse("accounts:password_change")
    client.force_login(alice)
    for _ in range(5):
        r = client.post(url, {"old_password": "wrong guess", "new_password1": "x" * 12, "new_password2": "x" * 12})
        assert r.status_code == 200
    new = "a different horse staple"
    r = client.post(url, {"old_password": PASSWORD, "new_password1": new, "new_password2": new})
    assert r.status_code == 429 and b"Wait an hour" in r.content
    alice.refresh_from_db()
    assert alice.check_password(PASSWORD) and revoked["users"] == []
    assert "password_change_rate_limited" in [e for e, _ in audits]
    clock.advance(HOUR)
    assert client.post(url, {"old_password": PASSWORD, "new_password1": new, "new_password2": new}).status_code == 302
