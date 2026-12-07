"""Sign-in, sign-up and settings wording and helpers that make the pages easier for non-technical people."""
import pytest
from django.test import Client
from django.urls import reverse

from apps.accounts.models import SetupToken
from apps.accounts.services import create_site_invite
from apps.accounts.tests.fixtures import PASSWORD
from apps.accounts.tests.test_auth import LOGIN, login
from apps.workspaces.models import Role
from apps.workspaces.services import create_workspace, invite_member

pytestmark = pytest.mark.django_db
SIGNUP = reverse("accounts:signup")


def test_lockout_page_links_back_to_sign_in(alice):
    a = Client(REMOTE_ADDR="203.0.113.30")
    for _ in range(5):
        r = login(a, password="wrong")
    assert r.status_code == 429 and f'href="{LOGIN}"' in r.content.decode()


def test_lockout_warning_from_third_wrong_try(alice):
    a = Client(REMOTE_ADDR="203.0.113.31")
    warning = b"after 5 wrong tries"
    for n in (1, 2):
        assert warning not in login(a, password="wrong").content
    for n in (3, 4):
        assert warning in login(a, password="wrong").content


def test_login_forgot_password_depends_on_email(client, settings):
    settings.EMAIL_ENABLED = True
    assert reverse("accounts:password_reset") in client.get(LOGIN).content.decode()
    settings.EMAIL_ENABLED = False
    html = client.get(LOGIN).content.decode()
    assert reverse("accounts:password_reset") not in html
    assert "Ask the person who runs this hub." in html


def test_signup_prefills_and_locks_the_invited_email(client, settings, alice):
    settings.REGISTRATION = "invite"
    token, _ = create_site_invite(alice, email="only@example.com")
    html = client.get(SIGNUP + f"?invite={token}").content.decode()
    assert 'value="only@example.com"' in html and "readonly" in html
    assert "This invite is for only@example.com" in html


def test_signup_prefill_escapes_the_email(client, settings, alice):
    settings.REGISTRATION = "invite"
    token, _ = create_site_invite(alice, email='x"<b>@example.com')
    html = client.get(SIGNUP + f"?invite={token}").content.decode()
    assert "<b>@example.com" not in html


def test_signup_prefills_workspace_invite_email(client, settings, alice):
    settings.REGISTRATION = "open"
    ws = create_workspace(alice, "Shop")
    token, _ = invite_member(ws, "friend@example.com", Role.VIEWER, alice)
    html = client.get(SIGNUP + f"?winvite={token}").content.decode()
    assert 'value="friend@example.com"' in html and "This invite is for friend@example.com" in html


def test_open_mode_bad_invite_is_a_notice_not_a_wall(client, settings):
    settings.REGISTRATION = "open"
    html = client.get(SIGNUP + "?invite=nope").content.decode()
    assert "isn't valid any more" in html and 'name="password1"' in html
    assert "isn't valid any more" not in client.get(SIGNUP).content.decode()


def test_settings_disables_notifications_without_email_and_keeps_them(client, settings, alice):
    alice.notify_print_failed = True
    alice.save()
    settings.EMAIL_ENABLED = False
    client.force_login(alice)
    html = client.get(reverse("accounts:settings")).content.decode()
    assert html.count("disabled") >= 3
    client.post(reverse("accounts:settings"), {"display_name": "Al"})
    alice.refresh_from_db()
    assert alice.notify_print_failed is True  # a disabled box isn't submitted; the saved choice stays


def test_logout_everywhere_asks_first(client, alice):
    client.force_login(alice)
    html = client.get(reverse("accounts:settings")).content.decode()
    assert "data-confirm=" in html and "Sign out on all your devices?" in html


def test_logout_returns_to_a_safe_next(client, alice):
    client.force_login(alice)
    r = client.post(reverse("accounts:logout"), {"next": "/w/invite/abc/"})
    assert r["Location"] == "/w/invite/abc/"
    client.force_login(alice)
    r = client.post(reverse("accounts:logout"), {"next": "https://evil.example.com/"})
    assert r["Location"] == reverse("accounts:login")


def test_password_change_errors_are_plain(client, alice):
    client.force_login(alice)
    url = reverse("accounts:password_change")
    html = client.post(url, {"old_password": "nope", "new_password1": "short", "new_password2": "other"}).content.decode()
    assert "That isn&#x27;t your current password" in html
    assert "The two new passwords don&#x27;t match." in html
    assert "’" not in html and "Your old password" not in html
    html = client.post(url, {"old_password": PASSWORD, "new_password1": "short", "new_password2": "short"}).content.decode()
    assert "too short. Use at least 10 characters" in html
    html = client.post(url, {"old_password": PASSWORD, "new_password1": "password123", "new_password2": "password123"}).content.decode()
    assert "too common" in html


def test_used_setup_link_is_friendly(client, make_user):
    make_user("boss@example.com", is_staff=True)
    r = client.get(reverse("accounts:setup", args=["whatever"]))
    html = r.content.decode()
    assert r.status_code == 404 and "already used" in html and f'href="{LOGIN}"' in html


def test_unknown_setup_link_does_not_claim_it_was_used(client):
    r = client.get(reverse("accounts:setup", args=["whatever"]))
    assert r.status_code == 404 and "already used" not in r.content.decode()
