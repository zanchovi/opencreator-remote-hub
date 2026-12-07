from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.contrib.sessions.models import Session
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import SiteInvite, User
from apps.core.models import AuditEvent
from apps.jobs.models import Job
from apps.printers.models import Device
from apps.workspaces.models import Membership, Workspace

from .conftest import PASSWORD

pytestmark = pytest.mark.django_db


@pytest.fixture
def target(db):
    return User.objects.create_user("target@example.com", PASSWORD)


@pytest.fixture
def ws(target):
    w = Workspace.objects.create(name="Garage", created_by=target)
    Membership.objects.create(workspace=w, user=target, role="owner")
    return w


@pytest.fixture
def device(ws, target):
    return Device.objects.create(
        workspace=ws, name="Ender", secret_hash="x" * 64, added_by=target, online=True, agent_version="1.2.3", pair_ip="10.0.0.9"
    )


@pytest.fixture
def revoked(monkeypatch):
    calls = {"users": [], "devices": []}
    monkeypatch.setattr("apps.printers.revocation.revoke_user_mqtt", lambda users: calls["users"].append(list(users)))
    monkeypatch.setattr("apps.printers.revocation.revoke_device", lambda d: calls["devices"].append(d.pk))
    return calls


def names(audits):
    return [e for e, _ in audits]


class TestReadPages:
    def test_overview(self, staff_client, device, ws, monkeypatch):
        Job.objects.create(workspace=ws, device=device, filename="a.3mf", action="store", cmd_id="c1")
        old = Job.objects.create(workspace=ws, device=device, filename="b.3mf", action="store", cmd_id="c2")
        Job.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=2))
        monkeypatch.setattr(
            "apps.staff.broker.requests.get",
            lambda *a, **k: SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"connections.count": 7}),
        )
        r = staff_client.get(reverse("staff:overview"))
        assert r.status_code == 200
        assert r.context["stats"] == {"users": 2, "workspaces": 1, "devices": 1, "online": 1, "jobs_24h": 1}
        assert r.context["broker"] == {"ok": True, "connections": 7}

    def test_overview_broker_unreachable(self, staff_client, monkeypatch):
        def boom(*a, **k):
            raise ConnectionError("secret-host")

        monkeypatch.setattr("apps.staff.broker.requests.get", boom)
        r = staff_client.get(reverse("staff:overview"))
        assert r.context["broker"] == {"ok": False}
        assert b"Unreachable" in r.content and b"secret-host" not in r.content

    def test_users_search_and_detail(self, staff_client, target, ws, device):
        r = staff_client.get(reverse("staff:users"), {"q": "targ"})
        assert [u.email for u in r.context["page"]] == ["target@example.com"]
        assert not staff_client.get(reverse("staff:users"), {"q": "nomatch"}).context["page"].object_list
        r = staff_client.get(reverse("staff:user_detail", args=[target.pk]))
        assert r.status_code == 200 and b"Garage" in r.content and b"Ender" in r.content

    def test_workspaces_and_devices(self, staff_client, ws, device):
        r = staff_client.get(reverse("staff:workspaces"))
        w = r.context["page"][0]
        assert (w.member_count, w.device_count) == (1, 1)
        assert staff_client.get(reverse("staff:workspace_detail", args=[ws.pk])).status_code == 200
        r = staff_client.get(reverse("staff:devices"))
        assert b"10.0.0.9" in r.content and b"1.2.3" in r.content and b"Garage" in r.content

    def test_audit_filter_and_pagination(self, staff_client):
        AuditEvent.objects.bulk_create([AuditEvent(event="a.x", fields={"k": "v"}) for _ in range(60)])
        AuditEvent.objects.create(event="b.y")
        r = staff_client.get(reverse("staff:audit"))
        assert len(r.context["page"]) == 50 and r.context["page"].paginator.num_pages == 2
        r = staff_client.get(reverse("staff:audit"), {"event": "b.y"})
        assert [e.event for e in r.context["page"]] == ["b.y"]

    def test_missing_objects_404(self, staff_client):
        assert staff_client.get(reverse("staff:user_detail", args=["nope"])).status_code == 404
        assert staff_client.get(reverse("staff:workspace_detail", args=["nope"])).status_code == 404


class TestUserActions:
    def test_deactivate(self, staff_client, target, revoked, audits):
        c = Client()
        c.force_login(target)
        other = Client()
        other.force_login(User.objects.create_user("o@example.com", PASSWORD))
        assert Session.objects.count() >= 3
        r = staff_client.post(reverse("staff:user_deactivate", args=[target.pk]))
        assert r.status_code == 302
        target.refresh_from_db()
        assert not target.is_active
        assert revoked["users"] and revoked["users"][0][0].pk == target.pk
        assert c.get(reverse("staff:overview")).status_code == 302  # session gone
        assert Session.objects.count() == 2  # staff + other survive
        assert "staff.user_deactivate" in names(audits)

    def test_cannot_deactivate_self(self, staff_client, staff_user, revoked):
        staff_client.post(reverse("staff:user_deactivate", args=[staff_user.pk]))
        staff_user.refresh_from_db()
        assert staff_user.is_active and not revoked["users"]

    def test_reactivate(self, staff_client, target, audits):
        User.objects.filter(pk=target.pk).update(is_active=False)
        staff_client.post(reverse("staff:user_reactivate", args=[target.pk]))
        target.refresh_from_db()
        assert target.is_active and "staff.user_reactivate" in names(audits)

    def test_non_superuser_cannot_grant_staff(self, staff_client, target, audits):
        r = staff_client.post(reverse("staff:user_make_staff", args=[target.pk]))
        target.refresh_from_db()
        assert r.status_code == 404 and not target.is_staff
        assert names(audits) == ["staff.staff_target_refused"]

    def test_cannot_grant_staff_to_inactive(self, staff_client, staff_user, target):
        User.objects.filter(pk=staff_user.pk).update(is_superuser=True)
        User.objects.filter(pk=target.pk).update(is_active=False)
        staff_client.post(reverse("staff:user_make_staff", args=[target.pk]))
        target.refresh_from_db()
        assert not target.is_staff

    def test_make_and_remove_staff(self, staff_client, staff_user, target, audits):
        User.objects.filter(pk=staff_user.pk).update(is_superuser=True)  # granting and removing staff takes a superuser
        staff_client.post(reverse("staff:user_make_staff", args=[target.pk]))
        target.refresh_from_db()
        assert target.is_staff
        staff_client.post(reverse("staff:user_remove_staff", args=[target.pk]))
        target.refresh_from_db()
        assert not target.is_staff
        assert names(audits) == ["staff.make_staff", "staff.remove_staff"]

    def test_cannot_destaff_self(self, staff_client, staff_user, audits):
        r = staff_client.post(reverse("staff:user_remove_staff", args=[staff_user.pk]), follow=True)
        staff_user.refresh_from_db()
        assert staff_user.is_staff and b"remove your own staff access" in r.content
        assert "staff.remove_staff" not in names(audits)

    def test_reset_link(self, staff_client, target, audits):
        r = staff_client.post(reverse("staff:user_reset_link", args=[target.pk]), {"reason": "  locked out,\nticket 42 "})
        assert r.status_code == 200 and r.context["reset_link"]
        assert "/accounts/reset/" in r.context["reset_link"] and "<" not in r.context["reset_link"]
        assert ("staff.reset_link", {"actor": mock.ANY, "ip": mock.ANY, "target": target.pk,
                                     "reason": "locked out, ticket 42"}) in audits

    @pytest.mark.parametrize("reason", [None, "", "ab", "  a  ", "x" * 201])
    def test_reset_link_needs_a_reason(self, staff_client, target, audits, reason):
        data = {} if reason is None else {"reason": reason}
        r = staff_client.post(reverse("staff:user_reset_link", args=[target.pk]), data)
        assert r.status_code == 400 and not r.context.get("reset_link")
        assert r.context["reset_form"].errors["reason"]
        assert "staff.reset_link" not in names(audits)

    def test_reset_link_reason_boundaries(self, staff_client, target, audits):
        for reason in ("abc", "x" * 200):
            r = staff_client.post(reverse("staff:user_reset_link", args=[target.pk]), {"reason": reason})
            assert r.status_code == 200 and r.context["reset_link"]
        assert [f["reason"] for e, f in audits if e == "staff.reset_link"] == ["abc", "x" * 200]

    def test_detail_page_has_reason_field(self, staff_client, target):
        assert b'name="reason"' in staff_client.get(reverse("staff:user_detail", args=[target.pk])).content

    def test_send_reset_needs_email(self, staff_client, target, settings, audits):
        settings.EMAIL_ENABLED = False
        staff_client.post(reverse("staff:user_send_reset", args=[target.pk]))
        assert not mail.outbox and "staff.reset_sent" not in names(audits)

    def test_send_reset(self, staff_client, target, settings, audits, django_capture_on_commit_callbacks):
        capture = django_capture_on_commit_callbacks
        settings.EMAIL_ENABLED = True
        with capture(execute=True):
            staff_client.post(reverse("staff:user_send_reset", args=[target.pk]))
        assert len(mail.outbox) == 1 and mail.outbox[0].to == ["target@example.com"]
        assert "/accounts/reset/" in mail.outbox[0].body
        assert "staff.reset_sent" in names(audits)

    def test_send_reset_needs_no_reason(self, staff_client, target, settings, audits, django_capture_on_commit_callbacks):
        capture = django_capture_on_commit_callbacks
        settings.EMAIL_ENABLED = True
        with capture(execute=True):
            staff_client.post(reverse("staff:user_send_reset", args=[target.pk]))
        assert len(mail.outbox) == 1 and "staff.reset_sent" in names(audits)

    def test_actions_are_post_only(self, staff_client, target):
        for n in ("user_deactivate", "user_reactivate", "user_make_staff", "user_remove_staff", "user_send_reset", "user_reset_link"):
            assert staff_client.get(reverse(f"staff:{n}", args=[target.pk])).status_code == 405

    def test_csrf_enforced(self, staff_user, totp, target):
        from .conftest import verified_client

        c = verified_client(staff_user, totp)
        c.handler.enforce_csrf_checks = True
        assert c.post(reverse("staff:user_make_staff", args=[target.pk])).status_code == 403
        target.refresh_from_db()
        assert not target.is_staff


class TestInvites:
    @pytest.fixture
    def services(self, monkeypatch, staff_user):
        created = []

        def create(created_by, email=None, days=7):
            inv = SiteInvite.objects.create(
                token_hash=f"h{len(created)}" * 8, email=email or "", created_by=created_by,
                expires_at=timezone.now() + timedelta(days=days),
            )
            created.append((created_by, email))
            return "tok123", inv

        monkeypatch.setattr("apps.accounts.services.create_site_invite", create, raising=False)
        monkeypatch.setattr("apps.accounts.services.invite_url", lambda t: f"https://hub.test/accounts/register/?invite={t}", raising=False)
        return created

    def test_create_shows_link_once_and_lists(self, staff_client, staff_user, services, audits, settings):
        settings.EMAIL_ENABLED = False
        r = staff_client.post(reverse("staff:invites"), {"email": ""})
        assert r.status_code == 200 and r.context["new_link"].endswith("tok123")
        assert services == [(staff_user, None)]
        assert "staff.invite_create" in names(audits)
        again = staff_client.get(reverse("staff:invites"))
        assert "new_link" not in again.context and b"tok123" not in again.content
        assert len(again.context["invites"]) == 1

    def test_create_with_email_sends(self, staff_client, services, monkeypatch, settings):
        settings.EMAIL_ENABLED = True
        sent = []
        monkeypatch.setattr("apps.core.email.send_templated", lambda to, tpl, ctx, **k: sent.append((to, tpl, ctx)) or True)
        r = staff_client.post(reverse("staff:invites"), {"email": "New@Example.com"})
        assert r.context["emailed"] and sent[0][0] == ["new@example.com"] and sent[0][1] == "staff/email/site_invite"
        assert sent[0][2]["invite_url"].endswith("tok123")

    def test_no_email_when_disabled(self, staff_client, services, monkeypatch, settings):
        settings.EMAIL_ENABLED = False
        send = mock.Mock()
        monkeypatch.setattr("apps.core.email.send_templated", send)
        staff_client.post(reverse("staff:invites"), {"email": "new@example.com"})
        send.assert_not_called()

    def test_invalid_email(self, staff_client, services):
        r = staff_client.post(reverse("staff:invites"), {"email": "not-an-email"})
        assert r.status_code == 200 and not services and b"valid email" in r.content

    def test_revoke(self, staff_client, staff_user, audits):
        inv = SiteInvite.objects.create(token_hash="a" * 64, expires_at=timezone.now() + timedelta(days=1))
        used = SiteInvite.objects.create(token_hash="b" * 64, expires_at=timezone.now(), used_at=timezone.now())
        assert staff_client.post(reverse("staff:invite_revoke", args=[used.pk])).status_code == 404
        assert staff_client.post(reverse("staff:invite_revoke", args=[inv.pk])).status_code == 302
        assert not SiteInvite.objects.filter(pk=inv.pk).exists() and SiteInvite.objects.filter(pk=used.pk).exists()
        assert "staff.invite_revoke" in names(audits)


class TestDeviceRevoke:
    def test_confirm_page_does_not_revoke(self, staff_client, device, revoked):
        r = staff_client.get(reverse("staff:device_revoke", args=[device.pk]))
        assert r.status_code == 200 and not revoked["devices"]

    def test_post_revokes(self, staff_client, device, revoked, audits):
        r = staff_client.post(reverse("staff:device_revoke", args=[device.pk]))
        assert r.status_code == 302 and revoked["devices"] == [device.pk]
        event, fields = audits[-1]
        assert event == "staff.device_revoke" and fields["device"] == device.pk

    def test_unknown_device(self, staff_client, revoked):
        assert staff_client.post(reverse("staff:device_revoke", args=["nope"])).status_code == 404
        assert not revoked["devices"]


def test_every_view_requires_staff(client, target, ws, device):
    urls = [
        reverse("staff:overview"), reverse("staff:users"), reverse("staff:user_detail", args=[target.pk]),
        reverse("staff:invites"), reverse("staff:workspaces"), reverse("staff:workspace_detail", args=[ws.pk]),
        reverse("staff:devices"), reverse("staff:device_revoke", args=[device.pk]), reverse("staff:audit"),
    ]
    for u in urls:
        assert client.get(u).status_code == 302, u
    client.force_login(target)
    for u in urls:
        assert client.get(u).status_code == 404, u
    for n in ("user_deactivate", "user_make_staff", "user_reset_link"):
        assert client.post(reverse(f"staff:{n}", args=[target.pk])).status_code == 404
        assert User.objects.get(pk=target.pk).is_active and not User.objects.get(pk=target.pk).is_staff


class TestStaffOnStaff:
    """Only a superuser acts on another staff account; a plain staff member gets a 404 and an audit row."""

    ACTIONS = ("user_deactivate", "user_reactivate", "user_remove_staff", "user_send_reset", "user_reset_link")

    @pytest.fixture
    def peer(self, db):
        return User.objects.create_user("peer@example.com", PASSWORD, is_staff=True)

    @pytest.fixture
    def superuser_client(self, staff_user, staff_client):
        User.objects.filter(pk=staff_user.pk).update(is_superuser=True)
        return staff_client

    @pytest.mark.parametrize("action", ACTIONS)
    def test_staff_cannot_act_on_staff(self, staff_client, peer, settings, revoked, audits, action):
        settings.EMAIL_ENABLED = True
        r = staff_client.post(reverse(f"staff:{action}", args=[peer.pk]), {"reason": "because I can"})
        assert r.status_code == 404
        peer.refresh_from_db()
        assert peer.is_active and peer.is_staff and not revoked["users"] and not mail.outbox
        assert audits == [("staff.staff_target_refused",
                           {"actor": mock.ANY, "ip": mock.ANY, "target": peer.pk, "action": action.removeprefix("user_")})]

    def test_superuser_target_is_staff_too(self, staff_client, revoked, audits):
        boss = User.objects.create_superuser("boss@example.com", PASSWORD)
        assert staff_client.post(reverse("staff:user_deactivate", args=[boss.pk])).status_code == 404
        boss.refresh_from_db()
        assert boss.is_active

    def test_refusal_is_stored(self, staff_client, peer, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            staff_client.post(reverse("staff:user_deactivate", args=[peer.pk]))
        assert AuditEvent.objects.filter(event="staff.staff_target_refused").exists()

    def test_superuser_can_deactivate_and_reactivate_staff(self, superuser_client, peer, revoked, audits):
        assert superuser_client.post(reverse("staff:user_deactivate", args=[peer.pk])).status_code == 302
        peer.refresh_from_db()
        assert not peer.is_active and revoked["users"]
        assert superuser_client.post(reverse("staff:user_reactivate", args=[peer.pk])).status_code == 302
        peer.refresh_from_db()
        assert peer.is_active

    def test_superuser_can_remove_staff(self, superuser_client, peer, audits):
        assert superuser_client.post(reverse("staff:user_remove_staff", args=[peer.pk])).status_code == 302
        peer.refresh_from_db()
        assert not peer.is_staff and "staff.remove_staff" in names(audits)

    def test_superuser_can_reset_staff(self, superuser_client, peer, settings, audits, django_capture_on_commit_callbacks):
        settings.EMAIL_ENABLED = True
        with django_capture_on_commit_callbacks(execute=True):
            superuser_client.post(reverse("staff:user_send_reset", args=[peer.pk]))
        assert len(mail.outbox) == 1
        r = superuser_client.post(reverse("staff:user_reset_link", args=[peer.pk]), {"reason": "lost 2FA phone"})
        assert r.status_code == 200 and r.context["reset_link"]
        assert "staff.staff_target_refused" not in names(audits)

    def test_staff_can_still_act_on_non_staff(self, staff_client, target, revoked):
        assert staff_client.post(reverse("staff:user_deactivate", args=[target.pk])).status_code == 302
        target.refresh_from_db()
        assert not target.is_active
