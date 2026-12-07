import pytest
from django.test import RequestFactory
from django.urls import reverse

from apps.printers.models import Device
from apps.workspaces import services
from apps.workspaces.middleware import CurrentWorkspaceMiddleware
from apps.workspaces.models import Membership, Role, Workspace, WorkspaceInvite

pytestmark = pytest.mark.django_db


@pytest.fixture
def team(alice, bob, carol):
    ws = services.create_workspace(alice, "Garage")
    Membership.objects.create(workspace=ws, user=bob, role=Role.OPERATOR)
    Membership.objects.create(workspace=ws, user=carol, role=Role.VIEWER)
    return ws


def mid(ws, user):
    return Membership.objects.get(workspace=ws, user=user).pk


def ws_urls(ws, alice, invite_id="01aaaaaaaaaaaaaaaaaaaaaaaa"):
    m = mid(ws, alice)
    return [
        ("get", reverse("workspaces:settings", args=[ws.pk]), {}),
        ("post", reverse("workspaces:settings", args=[ws.pk]), {"action": "rename", "name": "Pwned"}),
        ("post", reverse("workspaces:settings", args=[ws.pk]), {"action": "delete", "confirm_name": ws.name}),
        ("get", reverse("workspaces:members", args=[ws.pk]), {}),
        ("post", reverse("workspaces:member_invite", args=[ws.pk]), {"email": "x@example.com", "role": "owner"}),
        ("post", reverse("workspaces:member_role", args=[ws.pk, m]), {"role": "viewer"}),
        ("post", reverse("workspaces:member_remove", args=[ws.pk, m]), {}),
        ("post", reverse("workspaces:invite_revoke", args=[ws.pk, invite_id]), {}),
        ("post", reverse("workspaces:leave", args=[ws.pk]), {}),
    ]


OWNER_ONLY = {0, 1, 2, 4, 5, 6, 7}


# --- IDOR and roles --------------------------------------------------------------------------


def test_non_member_gets_404_everywhere(client, team, alice, mallory):
    _, inv = services.invite_member(team, "x@example.com", Role.VIEWER, alice)
    client.force_login(mallory)
    for method, url, data in ws_urls(team, alice, inv.pk):
        assert getattr(client, method)(url, data).status_code == 404, url
    team.refresh_from_db()
    assert team.name == "Garage" and Membership.objects.filter(workspace=team).count() == 3
    assert WorkspaceInvite.objects.filter(pk=inv.pk).exists()


def test_unknown_workspace_is_404(client, alice):
    client.force_login(alice)
    assert client.get(reverse("workspaces:members", args=["nope"])).status_code == 404


@pytest.mark.parametrize("who", ["bob", "carol"])
def test_operator_and_viewer_cannot_do_owner_actions(client, team, alice, who, request):
    user = request.getfixturevalue(who)
    _, inv = services.invite_member(team, "x@example.com", Role.VIEWER, alice)
    client.force_login(user)
    for i, (method, url, data) in enumerate(ws_urls(team, alice, inv.pk)):
        if i in OWNER_ONLY:
            assert getattr(client, method)(url, data).status_code == 404, url
    assert Membership.objects.get(workspace=team, user=alice).role == Role.OWNER
    assert WorkspaceInvite.objects.filter(pk=inv.pk).exists()
    assert WorkspaceInvite.objects.filter(workspace=team).count() == 1
    r = client.get(reverse("workspaces:members", args=[team.pk]))
    assert r.status_code == 200 and b"Invite someone" not in r.content and b"Leave Garage" in r.content


def test_anonymous_redirected_to_login(client, team, alice):
    for method, url, data in ws_urls(team, alice):
        r = getattr(client, method)(url, data)
        assert r.status_code == 302 and r["Location"].startswith(reverse("accounts:login"))


# --- Owner pages -----------------------------------------------------------------------------


def test_owner_members_page_invite_and_role_change(client, team, alice, bob, revoked, sent,
                                                   django_capture_on_commit_callbacks):
    client.force_login(alice)
    r = client.get(reverse("workspaces:members", args=[team.pk]))
    assert b"Invite someone" in r.content and b"No pending invites" in r.content
    r = client.post(reverse("workspaces:member_invite", args=[team.pk]), {"email": "dave@example.com", "role": "operator"})
    assert r.status_code == 200 and b"/w/invite/" in r.content  # copyable link shown
    r = client.get(reverse("workspaces:members", args=[team.pk]))
    assert b"dave@example.com" in r.content
    with django_capture_on_commit_callbacks(execute=True):
        r = client.post(reverse("workspaces:member_role", args=[team.pk, mid(team, bob)]), {"role": "viewer"})
    assert r.status_code == 302
    assert Membership.objects.get(workspace=team, user=bob).role == Role.VIEWER
    assert revoked["users"] == [[bob.pk]]


def test_invite_existing_member_shows_error(client, team, alice):
    client.force_login(alice)
    r = client.post(reverse("workspaces:member_invite", args=[team.pk]), {"email": "bob@example.com", "role": "viewer"})
    assert r.status_code == 400 and b"already a member" in r.content


def test_last_owner_protection_via_ui(client, team, alice):
    client.force_login(alice)
    r = client.post(reverse("workspaces:member_role", args=[team.pk, mid(team, alice)]), {"role": "viewer"}, follow=True)
    assert b"at least one owner" in r.content
    r = client.post(reverse("workspaces:leave", args=[team.pk]), follow=True)
    assert b"at least one owner" in r.content
    assert Membership.objects.get(workspace=team, user=alice).role == Role.OWNER


def test_rename_and_delete_with_typed_confirmation(client, team, alice, revoked, django_capture_on_commit_callbacks):
    Device.objects.create(workspace=team, name="P1", secret_hash="x")
    client.force_login(alice)
    url = reverse("workspaces:settings", args=[team.pk])
    assert client.post(url, {"action": "rename", "name": "Shop"}).status_code == 302
    team.refresh_from_db()
    assert team.name == "Shop"
    r = client.post(url, {"action": "delete", "confirm_name": "shop"})
    assert r.status_code == 400 and b"doesn" in r.content
    assert Workspace.objects.filter(pk=team.pk).exists()
    with django_capture_on_commit_callbacks(execute=True):
        r = client.post(url, {"action": "delete", "confirm_name": "Shop"})
    assert r["Location"] == reverse("workspaces:list")
    assert not Workspace.objects.filter(pk=team.pk).exists()
    assert len(revoked["devices"]) == 1


def test_personal_workspace_delete_refused(client, alice):
    ws = services.personal_workspace(alice)
    client.force_login(alice)
    r = client.post(reverse("workspaces:settings", args=[ws.pk]), {"action": "delete", "confirm_name": ws.name})
    assert r.status_code == 400
    assert Workspace.objects.filter(pk=ws.pk).exists()
    assert b"can&#x27;t be deleted" in r.content or b"can't be deleted" in r.content


def test_list_create_and_empty_state(client, alice, make_user):
    client.force_login(alice)
    r = client.get(reverse("workspaces:list"))
    assert b"Personal" in r.content
    r = client.post(reverse("workspaces:create"), {"name": "Lab"})
    ws = Workspace.objects.get(name="Lab")
    assert r["Location"] == reverse("workspaces:members", args=[ws.pk])
    assert client.session["workspace_id"] == ws.pk
    loner = make_user("loner@example.com", personal=False)
    client.force_login(loner)
    assert b"No workspaces yet" in client.get(reverse("workspaces:list")).content


def test_viewer_can_leave(client, team, carol, revoked, django_capture_on_commit_callbacks):
    client.force_login(carol)
    with django_capture_on_commit_callbacks(execute=True):
        r = client.post(reverse("workspaces:leave", args=[team.pk]))
    assert r["Location"] == reverse("workspaces:list")
    assert not Membership.objects.filter(workspace=team, user=carol).exists()
    assert revoked["users"] == [[carol.pk]]


# --- Switcher and middleware -----------------------------------------------------------------


def test_switch_to_member_workspace_and_safe_next(client, team, bob):
    client.force_login(bob)
    r = client.post(reverse("workspaces:switch"), {"workspace_id": team.pk, "next": "/files/"})
    assert r["Location"] == "/files/" and client.session["workspace_id"] == team.pk
    r = client.post(reverse("workspaces:switch"), {"workspace_id": team.pk, "next": "https://evil.example.com/"})
    assert r["Location"] == reverse("dashboard:home")


def test_switch_rejects_foreign_workspace(client, team, mallory):
    client.force_login(mallory)
    assert client.post(reverse("workspaces:switch"), {"workspace_id": team.pk}).status_code == 404
    assert "workspace_id" not in client.session
    assert client.get(reverse("workspaces:switch")).status_code == 405


def _request(user, session):
    from django.contrib.auth.models import AnonymousUser

    req = RequestFactory().get("/")
    req.user = user or AnonymousUser()
    req.session = session
    seen = {}

    def view(r):
        seen["ws"], seen["m"] = r.workspace, r.membership
        return None

    CurrentWorkspaceMiddleware(view)(req)
    return seen


def test_middleware_resolution(team, bob, alice, make_user):
    personal = services.personal_workspace(bob)
    assert _request(bob, {})["ws"] == personal
    assert _request(bob, {"workspace_id": team.pk})["ws"] == team
    assert _request(bob, {"workspace_id": team.pk})["m"].role == Role.OPERATOR
    session = {"workspace_id": services.personal_workspace(alice).pk}  # not bob's
    assert _request(bob, session)["ws"] == personal and "workspace_id" not in session
    assert _request(None, {})["ws"] is None
    loner = make_user("loner@example.com", personal=False)
    assert _request(loner, {})["ws"] is None and _request(loner, {})["m"] is None


def test_middleware_falls_back_to_first_membership(team, make_user):
    guest = make_user("guest@example.com", personal=False)
    Membership.objects.create(workspace=team, user=guest, role=Role.VIEWER)
    assert _request(guest, {})["ws"] == team


def test_middleware_is_lazy(django_assert_num_queries, bob):
    req = RequestFactory().get("/")
    req.user = bob
    req.session = {}
    with django_assert_num_queries(0):
        CurrentWorkspaceMiddleware(lambda r: None)(req)
    with django_assert_num_queries(1):
        assert req.workspace is not None
        assert req.membership.role == Role.OWNER


def test_context_processor_lists_workspaces(client, team, bob):
    client.force_login(bob)
    r = client.get(reverse("workspaces:list"))
    names = [ws.name for ws, _ in r.context["workspaces"]]
    assert names == ["Bob's printers", "Garage"]
    assert r.context["current_workspace"].name == "Bob's printers" and r.context["current_role"] == "owner"


# --- Invite accept page ----------------------------------------------------------------------


def test_invite_page_signed_out_hides_workspace_name(client, team, alice, settings):
    settings.REGISTRATION = "invite"
    token, _ = services.invite_member(team, "dave@example.com", Role.VIEWER, alice)
    r = client.get(reverse("workspaces:invite", args=[token]))
    assert r.status_code == 200
    assert b"Garage" not in r.content and b"Alice" not in r.content
    assert f"winvite={token}".encode() in r.content and b"next=" in r.content


def test_invite_page_wrong_email_rejected(client, team, alice, mallory):
    token, inv = services.invite_member(team, "dave@example.com", Role.OWNER, alice)
    client.force_login(mallory)
    r = client.get(reverse("workspaces:invite", args=[token]))
    assert r.status_code == 403 and b"Garage" not in r.content
    r = client.post(reverse("workspaces:invite", args=[token]))
    assert r.status_code == 403
    assert not Membership.objects.filter(workspace=team, user=mallory).exists()
    inv.refresh_from_db()
    assert inv.accepted_at is None


def test_invite_page_accept(client, team, alice, make_user, revoked, django_capture_on_commit_callbacks):
    token, _ = services.invite_member(team, "dave@example.com", Role.OPERATOR, alice)
    dave = make_user("dave@example.com")
    client.force_login(dave)
    r = client.get(reverse("workspaces:invite", args=[token]))
    assert b"Join Garage" in r.content
    with django_capture_on_commit_callbacks(execute=True):
        r = client.post(reverse("workspaces:invite", args=[token]))
    assert r.status_code == 302
    assert Membership.objects.get(workspace=team, user=dave).role == Role.OPERATOR
    assert client.session["workspace_id"] == team.pk
    assert revoked["users"] == [[dave.pk]]
    assert client.get(reverse("workspaces:invite", args=[token])).status_code == 404  # used


def test_invite_revoke_via_ui(client, team, alice):
    token, inv = services.invite_member(team, "dave@example.com", Role.VIEWER, alice)
    client.force_login(alice)
    r = client.post(reverse("workspaces:invite_revoke", args=[team.pk, inv.pk]))
    assert r.status_code == 302
    assert services.pending_invite(token) is None


# --- UX: labels, confirms, auto-saving roles ---------------------------------------------------------------


def test_members_page_confirms_destructive_actions_and_autosaves_roles(client, team, alice):
    services.invite_member(team, "dave@example.com", Role.VIEWER, alice)
    client.force_login(alice)
    html = client.get(reverse("workspaces:members", args=[team.pk])).content.decode()
    assert "Remove Bob" in html or "from Garage? They lose access to its printers and files." in html
    assert "Cancel the invite for dave@example.com?" in html
    assert "data-autosubmit" in html and "<noscript><button" in html
    assert html.count("<td") == html.count("<td data-label=")


def test_personal_workspace_cannot_be_left_and_says_so(client, alice):
    ws = Workspace.objects.get(created_by=alice, is_personal=True)
    client.force_login(alice)
    html = client.get(reverse("workspaces:members", args=[ws.pk])).content.decode()
    assert "so you can't leave it" in html and "Leave this workspace" not in html


def test_workspace_list_cells_are_labelled(client, team, alice):
    client.force_login(alice)
    html = client.get(reverse("workspaces:list")).content.decode()
    assert html.count("<td") == html.count("<td data-label=")
    assert 'data-label="Printers"' in html and 'data-label="People"' in html


def test_wrong_email_invite_page_offers_sign_out_that_returns_to_the_invite(client, team, alice, mallory):
    token, _ = services.invite_member(team, "dave@example.com", Role.OWNER, alice)
    client.force_login(mallory)
    html = client.get(reverse("workspaces:invite", args=[token])).content.decode()
    assert f'action="{reverse("accounts:logout")}"' in html
    assert f'name="next" value="{reverse("workspaces:invite", args=[token])}"' in html
