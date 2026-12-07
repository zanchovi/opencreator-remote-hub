from datetime import timedelta

import pytest
from django.utils import timezone

from apps.printers.models import Device
from apps.workspaces import services
from apps.workspaces.models import Membership, Role, Workspace, WorkspaceInvite
from apps.workspaces.services import WorkspaceError

pytestmark = pytest.mark.django_db


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    """Run on_commit callbacks (MQTT revocation happens after commit)."""
    return lambda: django_capture_on_commit_callbacks(execute=True)


@pytest.fixture
def team(alice, bob, carol):
    """Garage: alice owner, bob operator, carol viewer."""
    ws = services.create_workspace(alice, "Garage")
    Membership.objects.create(workspace=ws, user=bob, role=Role.OPERATOR)
    Membership.objects.create(workspace=ws, user=carol, role=Role.VIEWER)
    return ws


def member(ws, user):
    return Membership.objects.get(workspace=ws, user=user)


# --- Personal workspace ----------------------------------------------------------------------


def test_ensure_personal_is_idempotent(make_user):
    u = make_user("dana.smith@example.com", personal=False)
    a = services.ensure_personal(u)
    b = services.ensure_personal(u)
    assert a.pk == b.pk
    assert Workspace.objects.filter(created_by=u, is_personal=True).count() == 1
    assert Membership.objects.filter(user=u).count() == 1
    assert a.name == "Dana.smith's printers"
    assert member(a, u).role == Role.OWNER


def test_ensure_personal_uses_display_name_and_fits(make_user):
    u = make_user("x@example.com", personal=False, display_name="Z" * 80)
    ws = services.ensure_personal(u)
    assert len(ws.name) <= 80 and ws.name.endswith("'s printers")


def test_ensure_personal_prefers_display_name(make_user):
    u = make_user("dana@example.com", personal=False, display_name="  Dana S  ")
    assert services.ensure_personal(u).name == "Dana S's printers"


def test_personal_workspace_cannot_be_deleted_or_left(alice, commit):
    ws = services.personal_workspace(alice)
    with pytest.raises(WorkspaceError):
        services.delete_workspace(ws, alice)
    with pytest.raises(WorkspaceError):
        services.leave_workspace(ws, alice)


# --- Create / rename / delete ----------------------------------------------------------------


def test_create_and_rename(alice, bob, audits):
    ws = services.create_workspace(alice, "  Maker   space ")
    assert ws.name == "Maker space" and not ws.is_personal
    services.rename(ws, "Lab", alice)
    ws.refresh_from_db()
    assert ws.name == "Lab"
    with pytest.raises(WorkspaceError):
        services.create_workspace(alice, "   ")
    with pytest.raises(WorkspaceError):
        services.rename(ws, "Nope", bob)  # not a member
    assert [e for e, _ in audits] == ["workspace_created", "workspace_renamed"]


def test_delete_revokes_each_device_then_members(team, alice, bob, carol, revoked, commit):
    d1 = Device.objects.create(workspace=team, name="P1", secret_hash="x")
    d2 = Device.objects.create(workspace=team, name="P2", secret_hash="y")
    with pytest.raises(WorkspaceError):
        services.delete_workspace(team, bob)  # operator
    with commit():
        services.delete_workspace(team, alice)
    assert sorted(revoked["devices"]) == sorted([d1.pk, d2.pk])
    assert revoked["users"] == [sorted([alice.pk, bob.pk, carol.pk])]
    assert not Workspace.objects.filter(name="Garage").exists()


def test_delete_with_broker_down_is_fast(team, alice, monkeypatch, commit):
    """10 devices and a broker whose every call times out: one (mocked) timeout, the rest only queue."""
    import time

    import requests

    from apps.printers import broker_admin, revocation

    for i in range(10):
        Device.objects.create(workspace=team, name=f"P{i}", secret_hash=f"s{i}")
    monkeypatch.undo()  # the autouse `revoked` fake would hide the real revocation code
    attempts = []

    class TimingOut(requests.Session):
        def request(self, *a, **kw):
            attempts.append(a)
            time.sleep(0.05)
            raise requests.Timeout("timed out")

    shared = []
    real = broker_admin.BrokerAdmin

    def make():
        shared.append(real(api_url="http://emqx.invalid", api_key="k", api_secret="s", session=TimingOut()))
        return shared[-1]

    monkeypatch.setattr(revocation, "get_broker_admin", make)
    started = time.monotonic()
    with commit():
        services.delete_workspace(team, alice)
    assert time.monotonic() - started < 15
    assert len(shared) == 1 and shared[0].down
    assert len(attempts) == 1  # everything after the first failure only queued
    assert not Device.objects.filter(name__startswith="P").exists()
    assert len(broker_admin.pending_bans()) >= 20


# --- Roles and removal -----------------------------------------------------------------------


def test_change_role_revokes_that_user(team, alice, bob, revoked, commit):
    with commit():
        services.change_role(team, member(team, bob).pk, Role.VIEWER, alice)
    assert member(team, bob).role == Role.VIEWER
    assert revoked["users"] == [[bob.pk]]


def test_non_owner_cannot_change_roles_or_remove(team, bob, carol):
    with pytest.raises(WorkspaceError):
        services.change_role(team, member(team, carol).pk, Role.OWNER, bob)
    with pytest.raises(WorkspaceError):
        services.remove_member(team, member(team, carol).pk, bob)
    with pytest.raises(WorkspaceError):
        services.invite_member(team, "x@example.com", Role.VIEWER, bob)


def test_last_owner_cannot_be_demoted_removed_or_leave(team, alice, bob, make_user, revoked, commit):
    with pytest.raises(WorkspaceError, match="at least one owner"):
        services.change_role(team, member(team, alice).pk, Role.VIEWER, alice)
    with pytest.raises(WorkspaceError, match="at least one owner"):
        services.remove_member(team, member(team, alice).pk, alice)
    with pytest.raises(WorkspaceError, match="at least one owner"):
        services.leave_workspace(team, alice)
    assert member(team, alice).role == Role.OWNER
    # With a second owner, the first can step down.
    with commit():
        services.change_role(team, member(team, bob).pk, Role.OWNER, alice)
        services.leave_workspace(team, alice)
    assert not Membership.objects.filter(workspace=team, user=alice).exists()
    with pytest.raises(WorkspaceError, match="at least one owner"):
        services.leave_workspace(team, bob)
    assert revoked["users"] == [[bob.pk], [alice.pk]]


def test_personal_owner_stays_owner_of_personal_workspace(alice, bob, commit):
    ws = services.personal_workspace(alice)
    Membership.objects.create(workspace=ws, user=bob, role=Role.OWNER)
    with pytest.raises(WorkspaceError):
        services.change_role(ws, member(ws, alice).pk, Role.VIEWER, bob)
    with pytest.raises(WorkspaceError):
        services.remove_member(ws, member(ws, alice).pk, bob)
    with commit():
        services.leave_workspace(ws, bob)  # a guest in someone's personal workspace can leave


def test_remove_member_revokes(team, alice, carol, revoked, commit):
    with commit():
        services.remove_member(team, member(team, carol).pk, alice)
    assert not Membership.objects.filter(workspace=team, user=carol).exists()
    assert revoked["users"] == [[carol.pk]]


def test_member_of_other_workspace_cannot_be_targeted(team, alice, bob, mallory):
    other = services.personal_workspace(mallory)
    with pytest.raises(WorkspaceError):
        services.remove_member(team, member(other, mallory).pk, alice)
    assert Membership.objects.filter(workspace=other, user=mallory).exists()


# --- Invites ---------------------------------------------------------------------------------


def test_invite_and_accept(team, alice, make_user, revoked, sent, settings, commit):
    settings.EMAIL_ENABLED = True
    token, inv = services.invite_member(team, " Dave@Example.com ", Role.OPERATOR, alice)
    assert inv.email == "dave@example.com" and inv.token_hash != token
    assert inv.expires_at > timezone.now() + timedelta(days=6, hours=23)
    (to, template, ctx), = sent
    assert to == ["dave@example.com"] and template == "email/workspaces_invite" and token in ctx["invite_url"]
    dave = make_user("DAVE@example.com")
    with commit():
        m = services.accept_invite(token, dave)
    assert m.role == Role.OPERATOR and m.workspace_id == team.pk
    assert revoked["users"] == [[dave.pk]]
    with pytest.raises(WorkspaceError, match="expired or was already used"):
        services.accept_invite(token, dave)


def test_invite_without_smtp_sends_nothing(team, alice, sent, settings):
    settings.EMAIL_ENABLED = False
    services.invite_member(team, "x@example.com", Role.VIEWER, alice)
    assert sent == []


def test_accept_with_wrong_email_is_rejected(team, alice, mallory, revoked):
    token, inv = services.invite_member(team, "dave@example.com", Role.OWNER, alice)
    with pytest.raises(WorkspaceError, match="different email"):
        services.accept_invite(token, mallory)
    inv.refresh_from_db()
    assert inv.accepted_at is None
    assert not Membership.objects.filter(workspace=team, user=mallory).exists()
    assert revoked["users"] == []


def test_expired_invite_rejected(team, alice, make_user):
    token, inv = services.invite_member(team, "dave@example.com", Role.VIEWER, alice)
    WorkspaceInvite.objects.filter(pk=inv.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    with pytest.raises(WorkspaceError):
        services.accept_invite(token, make_user("dave@example.com"))


def test_reinvite_replaces_pending_and_member_cannot_be_invited(team, alice):
    old, _ = services.invite_member(team, "dave@example.com", Role.VIEWER, alice)
    services.invite_member(team, "dave@example.com", Role.OPERATOR, alice)
    assert services.pending_invite(old) is None
    assert WorkspaceInvite.objects.filter(workspace=team, email="dave@example.com").count() == 1
    with pytest.raises(WorkspaceError, match="already a member"):
        services.invite_member(team, "BOB@example.com", Role.VIEWER, alice)


def test_invite_never_lowers_existing_role(team, alice, bob, revoked, commit):
    Membership.objects.filter(workspace=team, user=bob).delete()
    token, _ = services.invite_member(team, "bob@example.com", Role.VIEWER, alice)
    Membership.objects.create(workspace=team, user=bob, role=Role.OWNER)  # joined another way meanwhile
    with commit():
        m = services.accept_invite(token, bob)
    assert m.role == Role.OWNER and revoked["users"] == []


def test_revoke_invite(team, alice, bob):
    token, inv = services.invite_member(team, "dave@example.com", Role.VIEWER, alice)
    with pytest.raises(WorkspaceError):
        services.revoke_invite(team, inv.pk, bob)
    services.revoke_invite(team, inv.pk, alice)
    assert services.pending_invite(token) is None


@pytest.mark.django_db
def test_create_workspace_caps(settings):
    from apps.accounts.models import User
    from apps.workspaces import services
    settings.MAX_WORKSPACES_PER_USER = 2
    u = User.objects.create_user("cap@example.com", "x-long-password-1")
    services.create_workspace(u, "One")
    services.create_workspace(u, "Two")
    with pytest.raises(services.WorkspaceError):
        services.create_workspace(u, "Three")
