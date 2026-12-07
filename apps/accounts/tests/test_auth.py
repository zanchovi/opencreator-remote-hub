import re

import pytest
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.management import call_command
from django.test import Client
from django.urls import reverse

from apps.accounts.models import SetupToken, User
from apps.accounts.services import make_verify_token
from apps.accounts.tests.fixtures import PASSWORD
from apps.core.email import send_templated as REAL_SEND_TEMPLATED
from apps.workspaces.models import Workspace

LOGIN = reverse("accounts:login")
pytestmark = pytest.mark.django_db


def login(c, email="alice@example.com", password=PASSWORD, **extra):
    return c.post(LOGIN, {"username": email, "password": password, **extra})


def user_sessions(user):
    return [s for s in Session.objects.all() if s.get_decoded().get("_auth_user_id") == user.pk]


# --- Login / logout --------------------------------------------------------------------------


def test_login_with_any_case_email_and_audit(client, alice, audits):
    r = login(client, "ALICE@Example.COM")
    assert r.status_code == 302 and r["Location"] == reverse("dashboard:home")
    assert client.session["_auth_user_id"] == alice.pk
    assert ("login_success", {"user": alice.pk, "ip": audits[-1][1]["ip"]}) in audits


def test_bad_password_generic_error_and_audit(client, alice, audits):
    r = login(client, password="wrong password here")
    assert r.status_code == 200
    assert b"don&#x27;t match" in r.content
    assert "_auth_user_id" not in client.session
    (event, fields), = audits
    assert event == "login_fail" and "alice" not in str(fields)


def test_unknown_email_gets_same_error(client):
    r = login(client, "nobody@example.com")
    assert b"don&#x27;t match" in r.content


def test_login_respects_safe_next_only(client, alice):
    r = login(client, next="/w/")
    assert r["Location"] == "/w/"
    client.logout()
    r = login(client, next="https://evil.example.com/")
    assert r["Location"] == reverse("dashboard:home")


def test_lockout_after_five_failures(alice, audits):
    a = Client(REMOTE_ADDR="203.0.113.10")
    for _ in range(4):
        assert login(a, password="wrong").status_code == 200
    r = login(a, password="wrong")
    assert r.status_code == 429
    assert b"Too many tries" in r.content
    r = login(a)  # even the right password, from that address
    assert r.status_code == 429
    assert "_auth_user_id" not in a.session
    assert "lockout" in [e for e, _ in audits]
    b = Client(REMOTE_ADDR="203.0.113.20")
    assert login(b).status_code == 302


def test_logout_is_post_only(client, alice):
    client.force_login(alice)
    assert client.get(reverse("accounts:logout")).status_code == 405
    assert "_auth_user_id" in client.session
    r = client.post(reverse("accounts:logout"))
    assert r.status_code == 302 and "_auth_user_id" not in client.session


def test_login_creates_missing_personal_workspace(client, make_user):
    admin = make_user("root@example.com", personal=False, is_staff=True)
    login(client, "root@example.com")
    assert Workspace.objects.filter(created_by=admin, is_personal=True).count() == 1


def test_inactive_user_cannot_login(client, alice):
    alice.is_active = False
    alice.save()
    assert b"don&#x27;t match" in login(client).content


# --- Email verification ----------------------------------------------------------------------


@pytest.fixture
def verify_on(settings):
    settings.EMAIL_ENABLED = True
    settings.REQUIRE_EMAIL_VERIFICATION = True
    settings.REGISTRATION = "open"


def test_signup_with_verification_required_does_not_log_in(client, verify_on, sent):
    r = client.post(reverse("accounts:signup"), {"email": "v@example.com", "display_name": "",
                                                 "password1": PASSWORD, "password2": PASSWORD})
    assert b"Check your email" in r.content
    assert "_auth_user_id" not in client.session
    (to, template, ctx), = sent
    assert to == ["v@example.com"] and template == "email/accounts_verify"
    assert "/accounts/verify/" in ctx["verify_url"]


def test_unverified_user_cannot_login_and_can_resend(client, verify_on, alice, sent):
    r = login(client)
    assert r["Location"] == reverse("accounts:verify_pending")
    assert "_auth_user_id" not in client.session
    page = client.get(reverse("accounts:verify_pending"))
    assert b"alice@example.com" in page.content
    for _ in range(3):
        client.post(reverse("accounts:verify_pending"))
    assert len(sent) == 3
    r = client.post(reverse("accounts:verify_pending"), follow=True)
    assert len(sent) == 3  # 3/hour/user
    assert b"try again in an hour" in r.content


def test_verify_link_marks_verified_then_login_works(client, verify_on, alice, sent):
    login(client)
    client.post(reverse("accounts:verify_pending"))
    url = sent[0][2]["verify_url"].removeprefix("http://localhost:8000")
    r = client.get(url)
    assert r.status_code == 302
    alice.refresh_from_db()
    assert alice.email_verified_at is not None
    assert login(client)["Location"] == reverse("dashboard:home")


def test_verify_link_expired_or_tampered(client, alice, monkeypatch):
    token = make_verify_token(alice)
    assert client.get(reverse("accounts:verify", args=[token + "x"])).status_code == 400
    import time
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3 * 86400 + 10)
    assert client.get(reverse("accounts:verify", args=[token])).status_code == 400
    alice.refresh_from_db()
    assert alice.email_verified_at is None


def test_verification_not_enforced_without_smtp(client, settings, alice):
    settings.REQUIRE_EMAIL_VERIFICATION = True
    settings.EMAIL_ENABLED = False
    assert login(client)["Location"] == reverse("dashboard:home")


def test_verify_pending_needs_a_user(client):
    assert client.get(reverse("accounts:verify_pending"))["Location"] == LOGIN


# --- Password reset (real send_templated, locmem backend) ------------------------------------


@pytest.fixture
def real_email(monkeypatch, settings):
    monkeypatch.setattr("apps.core.email.send_templated", REAL_SEND_TEMPLATED)  # drop the recording fake
    settings.EMAIL_ENABLED = True
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"


def test_password_reset_flow(client, alice, real_email, revoked, django_capture_on_commit_callbacks):
    other = Client()
    other.force_login(alice)
    with django_capture_on_commit_callbacks(execute=True):
        r = client.post(reverse("accounts:password_reset"), {"email": "ALICE@example.com"})
    assert r["Location"] == reverse("accounts:password_reset_done")
    (msg,) = mail.outbox
    assert msg.to == ["alice@example.com"] and "Reset your" in msg.subject
    link = re.search(r"http://localhost:8000(/accounts/reset/\S+/)", msg.body).group(1)
    r = client.get(link)  # Django swaps the token into the session and redirects
    r = client.get(r["Location"])
    assert b"Choose a new password" in r.content
    new = "a different horse staple"
    r = client.post(r.wsgi_request.path, {"new_password1": new, "new_password2": new})
    assert r["Location"] == reverse("accounts:password_reset_complete")
    alice.refresh_from_db()
    assert alice.check_password(new)
    assert user_sessions(alice) == []
    assert revoked["users"] == [[alice.pk]]
    assert client.get(link).status_code in (200, 302)
    assert b"doesn" in client.get(link, follow=True).content  # used link is dead


def test_password_reset_unknown_email_looks_the_same(client, real_email, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        r = client.post(reverse("accounts:password_reset"), {"email": "nobody@example.com"})
    assert r["Location"] == reverse("accounts:password_reset_done")
    assert mail.outbox == []


def test_password_reset_limits(client, alice, real_email, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        for _ in range(4):
            client.post(reverse("accounts:password_reset"), {"email": "alice@example.com"})
    assert len(mail.outbox) == 3  # 3/hour/email, silently
    client.post(reverse("accounts:password_reset"), {"email": "x@example.com"})
    r = client.post(reverse("accounts:password_reset"), {"email": "y@example.com"})
    assert r.status_code == 429  # 5/min/IP


def test_password_reset_without_smtp_says_ask_admin(client, settings, sent):
    settings.EMAIL_ENABLED = False
    r = client.get(reverse("accounts:password_reset"))
    assert b"Ask the person who runs this hub" in r.content
    client.post(reverse("accounts:password_reset"), {"email": "alice@example.com"})
    assert sent == []


# --- Password change and sessions ------------------------------------------------------------


def test_password_change_keeps_this_session_kills_others_and_revokes(client, alice, revoked):
    other = Client()
    other.force_login(alice)
    login(client)
    new = "a different horse staple"
    r = client.post(reverse("accounts:password_change"),
                    {"old_password": PASSWORD, "new_password1": new, "new_password2": new})
    assert r["Location"] == reverse("accounts:settings")
    assert client.get(reverse("accounts:settings")).status_code == 200  # still signed in here
    assert other.get(reverse("accounts:settings")).status_code == 302  # signed out there
    assert [s.session_key for s in user_sessions(alice)] == [client.session.session_key]
    assert revoked["users"] == [[alice.pk]]


def test_password_change_wrong_old_password(client, alice, revoked):
    client.force_login(alice)
    r = client.post(reverse("accounts:password_change"),
                    {"old_password": "nope", "new_password1": "x" * 12, "new_password2": "x" * 12})
    assert r.status_code == 200 and revoked["users"] == []


def test_logout_everywhere(client, alice, bob, revoked):
    other = Client()
    other.force_login(alice)
    bobs = Client()
    bobs.force_login(bob)
    client.force_login(alice)
    assert client.get(reverse("accounts:logout_everywhere")).status_code == 405
    r = client.post(reverse("accounts:logout_everywhere"))
    assert r["Location"] == LOGIN
    assert user_sessions(alice) == []
    assert len(user_sessions(bob)) == 1
    assert other.get(reverse("accounts:settings")).status_code == 302
    assert revoked["users"] == [[alice.pk]]


# --- Settings --------------------------------------------------------------------------------


def test_settings_page_saves_and_mentions_email_off(client, settings, alice):
    settings.EMAIL_ENABLED = False
    client.force_login(alice)
    assert b"This hub can't send email yet" in client.get(reverse("accounts:settings")).content
    r = client.post(reverse("accounts:settings"), {"display_name": "  Al  ", "notify_print_failed": "on"})
    assert r.status_code == 302
    alice.refresh_from_db()
    assert alice.display_name == "Al"
    # Email is off, so the notification boxes are locked: the saved choices stay as they were.
    assert (alice.notify_print_finished, alice.notify_print_failed, alice.notify_printer_offline) == (True, True, False)
    settings.EMAIL_ENABLED = True
    assert b"can't send email yet" not in client.get(reverse("accounts:settings")).content
    client.post(reverse("accounts:settings"), {"display_name": "Al", "notify_print_failed": "on"})
    alice.refresh_from_db()
    assert (alice.notify_print_finished, alice.notify_print_failed, alice.notify_printer_offline) == (False, True, False)


def test_settings_requires_login(client):
    assert client.get(reverse("accounts:settings"))["Location"].startswith(LOGIN)


# --- First admin setup -----------------------------------------------------------------------


def setup_token(capsys):
    call_command("ensure_setup_token")
    out = capsys.readouterr().out
    m = re.search(r"First start: create the admin at http://localhost:8000/accounts/setup/(\S+)/", out)
    return m.group(1) if m else None


def admin_form(email="admin@example.com"):
    return {"email": email, "password1": PASSWORD, "password2": PASSWORD}


def test_setup_token_single_use(client, capsys):
    token = setup_token(capsys)
    assert token and SetupToken.objects.count() == 1
    url = reverse("accounts:setup", args=[token])
    assert client.get(url).status_code == 200
    r = client.post(url, admin_form())
    assert r.status_code == 302
    admin = User.objects.get(email="admin@example.com")
    assert admin.is_staff and admin.is_superuser and admin.email_verified_at
    assert client.session["_auth_user_id"] == admin.pk
    assert Workspace.objects.filter(created_by=admin, is_personal=True).exists()
    assert SetupToken.objects.count() == 0
    c2 = Client()
    assert c2.get(url).status_code == 404
    assert c2.post(url, admin_form("second@example.com")).status_code == 404
    assert setup_token(capsys) is None  # no-op once staff exists


def test_setup_token_replaced_and_wrong_token_404(client, capsys):
    first = setup_token(capsys)
    second = setup_token(capsys)
    assert first != second and SetupToken.objects.count() == 1
    assert client.get(reverse("accounts:setup", args=[first])).status_code == 404
    assert client.get(reverse("accounts:setup", args=["guess"])).status_code == 404
    assert client.get(reverse("accounts:setup", args=[second])).status_code == 200


def test_setup_closed_when_staff_exists(client, capsys, make_user):
    token = setup_token(capsys)
    make_user("boss@example.com", is_staff=True)
    assert client.get(reverse("accounts:setup", args=[token])).status_code == 404


def test_setup_rejects_existing_email(client, capsys, alice):
    token = setup_token(capsys)
    r = client.post(reverse("accounts:setup", args=[token]), admin_form("alice@example.com"))
    assert r.status_code == 200 and b"already has an account" in r.content
    assert SetupToken.objects.count() == 1 and not User.objects.filter(is_staff=True).exists()


def test_lockout_emails_staff_once_per_hour(audits, settings, mailoutbox):
    settings.STAFF_EMAIL = "ops@example.com"
    a = Client(REMOTE_ADDR="203.0.113.30")
    for _ in range(5):
        login(a, password="wrong")
    assert login(a, password="wrong").status_code == 429
    assert len(mailoutbox) == 1 and mailoutbox[0].to == ["ops@example.com"]
    assert "alice" not in mailoutbox[0].body and "203.0.113.30" not in mailoutbox[0].body
