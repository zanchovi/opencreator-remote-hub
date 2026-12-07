"""An email-bound invite proves the email only when the hub verifies emails (finding 2)."""

import pytest
from django.urls import reverse

from apps.workspaces import services
from apps.workspaces.models import Membership, Role
from apps.workspaces.services import WorkspaceError

pytestmark = pytest.mark.django_db
WARNING = b"Anyone with this link can join as operator. Send it only to dave@example.com."


@pytest.fixture
def garage(alice):
    return services.create_workspace(alice, "Garage")


@pytest.fixture
def verify_on(settings):
    settings.EMAIL_ENABLED = True
    settings.REQUIRE_EMAIL_VERIFICATION = True


def create_invite(client, ws, alice):
    client.force_login(alice)
    return client.post(reverse("workspaces:member_invite", args=[ws.pk]), {"email": "dave@example.com", "role": "operator"})


@pytest.mark.parametrize("email_enabled,require", [(False, False), (False, True), (True, False)])
def test_link_warning_when_emails_are_not_verified(client, garage, alice, settings, email_enabled, require):
    settings.EMAIL_ENABLED, settings.REQUIRE_EMAIL_VERIFICATION = email_enabled, require
    r = create_invite(client, garage, alice)
    assert r.status_code == 200 and WARNING in r.content


def test_no_link_warning_when_emails_are_verified(client, garage, alice, verify_on):
    r = create_invite(client, garage, alice)
    assert r.status_code == 200 and b"/w/invite/" in r.content and b"Anyone with this link" not in r.content


def test_unverified_user_cannot_accept(client, garage, alice, make_user, verify_on):
    token, inv = services.invite_member(garage, "dave@example.com", Role.OPERATOR, alice)
    dave = make_user("dave@example.com")
    client.force_login(dave)  # e.g. a session from before verification was required
    r = client.get(reverse("workspaces:invite", args=[token]))
    assert r.status_code == 403 and b"Confirm your email first" in r.content and b"Garage" not in r.content
    assert client.post(reverse("workspaces:invite", args=[token])).status_code == 403
    with pytest.raises(WorkspaceError, match="Confirm your email"):
        services.accept_invite(token, dave)
    with pytest.raises(WorkspaceError, match="Confirm your email"):
        services.accept_invite_by_id(inv.pk, dave)
    assert not Membership.objects.filter(workspace=garage, user=dave).exists()
    assert services.pending_invite(token) is not None  # still usable once verified


def test_verified_user_can_accept(client, garage, alice, make_user, verify_on, django_capture_on_commit_callbacks):
    from django.utils import timezone

    token, _ = services.invite_member(garage, "dave@example.com", Role.OPERATOR, alice)
    dave = make_user("dave@example.com", email_verified_at=timezone.now())
    client.force_login(dave)
    assert b"Join Garage" in client.get(reverse("workspaces:invite", args=[token])).content
    with django_capture_on_commit_callbacks(execute=True):
        assert client.post(reverse("workspaces:invite", args=[token])).status_code == 302
    assert Membership.objects.get(workspace=garage, user=dave).role == Role.OPERATOR


def test_accept_by_id_checks_email_and_state(garage, alice, mallory, make_user):
    _, inv = services.invite_member(garage, "dave@example.com", Role.VIEWER, alice)
    with pytest.raises(WorkspaceError, match="different email"):
        services.accept_invite_by_id(inv.pk, mallory)
    with pytest.raises(WorkspaceError, match="expired"):
        services.accept_invite_by_id("", mallory)
    dave = make_user("dave@example.com")
    assert services.accept_invite_by_id(inv.pk, dave).workspace_id == garage.pk
    with pytest.raises(WorkspaceError, match="expired or was already used"):
        services.accept_invite_by_id(inv.pk, dave)
