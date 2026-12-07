"""Invite throttling (finding 1): an invite mails any address and, with REGISTRATION=invite, opens sign-up, so
invite_member limits it per sender, workspace and recipient, and invites to unknown addresses more tightly."""

import pytest
from django.template.loader import render_to_string
from django.urls import reverse

from apps.workspaces import services
from apps.workspaces.models import Membership, Role, WorkspaceInvite
from apps.workspaces.services import INVITE_RATE_LIMITED, WorkspaceError

pytestmark = pytest.mark.django_db
HOUR, DAY = 3600, 86400


@pytest.fixture
def garage(alice):
    return services.create_workspace(alice, "Garage")


@pytest.fixture
def people(make_user):
    """people(n, prefix): n addresses that already have accounts (so the new-account limit stays out of it)."""
    def make(n, prefix="p"):
        return [make_user(f"{prefix}{i}@example.com", personal=False).email for i in range(n)]

    return make


def invite(ws, email, by):
    return services.invite_member(ws, email, Role.VIEWER, by)


def refused(audits):
    return [f["limit"] for e, f in audits if e == "invite_rate_limited"]


def test_eleventh_invite_in_an_hour_is_refused(garage, alice, people, clock, audits, sent, settings):
    settings.EMAIL_ENABLED = True
    emails = people(12)
    for email in emails[:10]:
        invite(garage, email, alice)
    with pytest.raises(WorkspaceError, match="^You've sent a lot of invites today. Try again tomorrow.$"):
        invite(garage, emails[10], alice)
    assert refused(audits) == ["user_hour"]
    assert not WorkspaceInvite.objects.filter(email=emails[10]).exists()
    assert len(sent) == 10  # nothing mailed for the refused one
    clock.advance(HOUR)
    invite(garage, emails[11], alice)


def test_thirty_per_day_per_sender(garage, alice, people, clock, audits, make_user):
    emails = people(31)
    other = services.create_workspace(alice, "Shed")  # the per-sender limit spans workspaces
    for i, email in enumerate(emails[:30]):
        if i and i % 10 == 0:
            clock.advance(HOUR)
        invite(garage if i < 15 else other, email, alice)
    clock.advance(HOUR)
    with pytest.raises(WorkspaceError, match="lot of invites"):
        invite(other, emails[30], alice)
    assert refused(audits) == ["user_day"]
    clock.advance(DAY)
    invite(other, emails[30], alice)


def test_thirty_per_day_per_workspace(garage, alice, people, make_user, clock, audits):
    dave = make_user("dave@example.com")
    Membership.objects.create(workspace=garage, user=dave, role=Role.OWNER)
    emails = people(31)
    for i, email in enumerate(emails[:30]):
        if i and i % 5 == 0:
            clock.advance(HOUR)
        invite(garage, email, alice if i % 2 else dave)  # 15 each: neither sender is near their own limit
    with pytest.raises(WorkspaceError, match="lot of invites"):
        invite(garage, emails[30], dave)
    assert refused(audits) == ["ws_day"]


def test_three_per_day_per_recipient(garage, alice, bob, people, clock, audits):
    target = people(1)[0]
    for _ in range(3):
        invite(garage, target.upper(), alice)  # any case is the same recipient
    with pytest.raises(WorkspaceError, match="lot of invites"):
        invite(garage, target, alice)
    bobs = services.create_workspace(bob, "Bob's shop")
    with pytest.raises(WorkspaceError, match="lot of invites"):  # per address, whoever sends
        invite(bobs, f" {target} ", bob)
    assert refused(audits) == ["to_day", "to_day"]
    invite(bobs, people(1, "q")[0], bob)  # bob himself isn't blocked
    clock.advance(DAY)
    invite(bobs, target, bob)


def test_five_per_day_to_addresses_without_an_account(garage, alice, people, clock, audits):
    for i in range(5):
        invite(garage, f"stranger{i}@example.com", alice)
    with pytest.raises(WorkspaceError, match="lot of invites"):
        invite(garage, "stranger5@example.com", alice)
    assert refused(audits) == ["new_day"]
    invite(garage, people(1)[0], alice)  # people who already have an account still can be
    clock.advance(DAY)
    invite(garage, "stranger5@example.com", alice)


def test_refused_validation_does_not_count(garage, alice, bob, people, clock):
    Membership.objects.create(workspace=garage, user=bob, role=Role.VIEWER)
    for _ in range(12):
        with pytest.raises(WorkspaceError, match="already a member"):
            invite(garage, "bob@example.com", alice)
    for email in people(10):
        invite(garage, email, alice)


def test_non_owner_is_refused_before_any_counting(garage, bob, clock, audits):
    for _ in range(12):
        with pytest.raises(WorkspaceError, match="Only an owner"):
            invite(garage, "x@example.com", bob)
    assert refused(audits) == []


def test_limit_shown_on_members_page(client, garage, alice, people, clock):
    client.force_login(alice)
    url = reverse("workspaces:member_invite", args=[garage.pk])
    emails = people(11)
    for email in emails[:10]:
        assert client.post(url, {"email": email, "role": "viewer"}).status_code == 200
    r = client.post(url, {"email": emails[10], "role": "viewer"})
    assert r.status_code == 400 and INVITE_RATE_LIMITED.replace("'", "&#x27;").encode() in r.content


# --- What the email may say -------------------------------------------------------------------


def render_invite(ctx):
    ctx = {**ctx, "site_name": "Hub", "site_url": "https://hub.example"}
    return (" ".join(render_to_string("email/workspaces_invite.subject.txt", ctx).split()),
            render_to_string("email/workspaces_invite.txt", ctx),
            render_to_string("email/workspaces_invite.html", ctx))


def test_invite_email_quotes_and_clamps_names(alice, settings, sent, clock):
    settings.EMAIL_ENABLED = True
    alice.display_name = "Support\nTeam: your account is locked, call 555-0100 now or lose it"
    alice.save()
    ws = services.create_workspace(alice, "URGENT verify at evil.example " + "x" * 45)
    services.invite_member(ws, "dave@example.com", Role.VIEWER, alice)
    (_, _, ctx), = sent
    assert len(ctx["workspace_name"]) == 40 and ctx["workspace_name"].endswith("…")
    assert len(ctx["inviter"]) == 40 and "\n" not in ctx["inviter"]
    assert ctx["inviter"].startswith("Support Team: your account")
    subject, text, html = render_invite(ctx)
    assert subject == "You're invited to a workspace on Hub"
    assert f'Workspace: "{ctx["workspace_name"]}"' in text and f'Invited by: "{ctx["inviter"]}"' in text
    assert "x" * 40 not in text + html
    assert f"&ldquo;{ctx['workspace_name']}&rdquo;" in html
    assert ">Join the workspace</a>" in html  # the link text is ours, not theirs


def test_short_names_are_untouched(alice, settings, sent, clock):
    settings.EMAIL_ENABLED = True
    ws = services.create_workspace(alice, "Garage")
    services.invite_member(ws, "dave@example.com", Role.VIEWER, alice)
    assert sent[0][2]["workspace_name"] == "Garage" and sent[0][2]["inviter"] == "Alice"
    subject, text, html = render_invite(sent[0][2])
    assert "Garage" not in subject and "Alice" not in subject
    assert 'Workspace: "Garage"' in text and "&lt;" not in text
