import time

import pytest
from django.contrib.sessions.models import Session
from django.test import Client
from django.urls import reverse
from django_otp.oath import totp as oath_totp
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.accounts.models import User

from .conftest import PASSWORD, verified_client


def code_for(device) -> str:
    return f"{oath_totp(device.bin_key, step=device.step, t0=device.t0, digits=device.digits):06d}"


def login(client, email="staff@example.com", password=PASSWORD):
    return client.post(reverse("staff:login"), {"username": email, "password": password})


@pytest.mark.django_db
class TestGate:
    def test_anonymous_redirects_to_login(self, client):
        r = client.get(reverse("staff:overview"))
        assert r.status_code == 302 and r.url.startswith(reverse("staff:login"))

    def test_non_staff_gets_404(self, client):
        client.force_login(User.objects.create_user("u@example.com", PASSWORD))
        assert client.get(reverse("staff:overview")).status_code == 404

    def test_staff_without_otp_redirects_to_verify(self, client, staff_user, totp):
        client.force_login(staff_user)
        r = client.get(reverse("staff:overview"))
        assert r.status_code == 302 and r.url.startswith(reverse("staff:verify"))

    def test_deactivated_staff_cannot_use_session(self, staff_client, staff_user):
        User.objects.filter(pk=staff_user.pk).update(is_active=False)
        assert staff_client.get(reverse("staff:overview")).status_code == 302

    def test_verified_staff_ok_and_no_store(self, staff_client):
        r = staff_client.get(reverse("staff:overview"))
        assert r.status_code == 200 and "no-store" in r["Cache-Control"]
        assert b"Staff portal" in r.content


@pytest.mark.django_db
class TestLogin:
    def test_bad_password_generic_and_audited(self, client, staff_user, audits):
        r = login(client, password="wrong")
        assert r.status_code == 200 and b"Invalid credentials" in r.content
        assert [e for e, _ in audits] == ["login_fail"]

    def test_non_staff_cannot_sign_in(self, client, audits):
        User.objects.create_user("u@example.com", PASSWORD)
        r = login(client, "u@example.com")
        assert b"Invalid credentials" in r.content and "_auth_user_id" not in client.session

    def test_password_ok_goes_to_verify_when_enrolled(self, client, staff_user, totp):
        r = login(client)
        assert r.status_code == 302 and r.url == reverse("staff:verify")
        assert client.session.get_expiry_age() <= 12 * 3600

    def test_password_ok_goes_to_enroll_when_not(self, client, staff_user):
        assert login(client).url == reverse("staff:enroll")

    def test_next_is_not_an_open_redirect(self, client, staff_user, totp):
        r = client.post(reverse("staff:login"), {"username": "staff@example.com", "password": PASSWORD, "next": "https://evil.test/"})
        assert "evil.test" not in r.url


@pytest.mark.django_db
class TestVerify:
    def test_totp_flow(self, client, staff_user, totp, audits):
        login(client)
        r = client.post(reverse("staff:verify"), {"token": code_for(totp)})
        assert r.status_code == 302 and r.url == reverse("staff:overview")
        assert client.get(reverse("staff:overview")).status_code == 200
        assert client.session.get_expiry_age() <= 12 * 3600
        assert "staff.login" in [e for e, _ in audits]

    def test_wrong_code(self, client, staff_user, totp, audits):
        login(client)
        r = client.post(reverse("staff:verify"), {"token": "000000"})
        assert r.status_code == 200 and b"Invalid code" in r.content
        assert client.get(reverse("staff:overview")).status_code == 302
        assert "otp_fail" in [e for e, _ in audits]

    def test_recovery_code_single_use(self, client, staff_user, totp):
        dev = StaticDevice.objects.create(user=staff_user, name="r", confirmed=True)
        dev.token_set.create(token="abcdefgh")
        login(client)
        assert client.post(reverse("staff:verify"), {"token": "abcd-efgh"}).url == reverse("staff:overview")
        c2 = Client()
        login(c2)
        assert b"Invalid code" in c2.post(reverse("staff:verify"), {"token": "abcdefgh"}).content

    def test_verify_requires_password_step(self, client):
        assert client.get(reverse("staff:verify")).url.startswith(reverse("staff:login"))


@pytest.mark.django_db
class TestEnroll:
    def test_enroll_flow(self, client, staff_user, audits):
        login(client)
        r = client.get(reverse("staff:enroll"))
        assert r.status_code == 200 and b"data:image/svg+xml;base64," in r.content
        device = TOTPDevice.objects.get(user=staff_user, confirmed=False)
        bad = client.post(reverse("staff:enroll"), {"token": "000000"})
        assert b"Invalid code" in bad.content
        throttled = client.post(reverse("staff:enroll"), {"token": code_for(device)})
        assert throttled.status_code == 429  # a failure starts the django-otp throttle window
        TOTPDevice.objects.filter(pk=device.pk).update(throttling_failure_count=0, throttling_failure_timestamp=None)
        ok = client.post(reverse("staff:enroll"), {"token": code_for(device)})
        assert ok.status_code == 200 and ok.content.count(b"<code>") == 10
        assert TOTPDevice.objects.get(pk=device.pk).confirmed
        assert StaticDevice.objects.get(user=staff_user).token_set.count() == 10
        assert client.get(reverse("staff:overview")).status_code == 200
        names = [e for e, _ in audits]
        assert "staff.enroll" in names and "otp_fail" in names

    def test_cannot_enroll_second_device_with_password_only(self, client, staff_user, totp):
        login(client)
        r = client.get(reverse("staff:enroll"))
        assert r.status_code == 302 and r.url == reverse("staff:verify")
        assert TOTPDevice.objects.filter(user=staff_user).count() == 1


@pytest.mark.django_db
def test_logout_is_post_only_and_audited(staff_client, audits):
    assert staff_client.get(reverse("staff:logout")).status_code == 405
    r = staff_client.post(reverse("staff:logout"))
    assert r.status_code == 302
    assert staff_client.get(reverse("staff:overview")).status_code == 302
    assert "staff.logout" in [e for e, _ in audits]


def test_staff_urls_not_mounted_for_public_role():
    import subprocess
    import sys

    code = (
        "import django; django.setup();"
        "from django.urls import reverse, NoReverseMatch\n"
        "try:\n reverse('staff:overview'); print('RESOLVED')\n"
        "except NoReverseMatch: print('ABSENT')\n"
    )
    import os

    env = {**os.environ, "ROLE": "public", "DJANGO_SETTINGS_MODULE": "config.settings", "DJANGO_DEBUG": "1"}
    env.pop("DJANGO_TESTING", None)
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert "ABSENT" in out.stdout, out.stderr[-800:]


def test_public_urlconf_has_no_staff_namespace():
    from config import urls_public

    assert not any(getattr(p, "namespace", None) == "staff" for p in urls_public.urlpatterns)
