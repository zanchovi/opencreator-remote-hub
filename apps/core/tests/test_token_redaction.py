"""Every token-bearing route (built with reverse()) must leave no token in filtered logs or gunicorn access logs."""
import importlib.util
import logging
from pathlib import Path

import pytest
from django.urls import reverse

from apps.core.logging import RedactTokensFilter, redact

TOKEN = "Tk3n-SECRET_abcDEF1234567890"
UID = "MzBhYmNkZWY"
RESET_TOKEN = "c4x9z2-0123456789abcdef0123456789abcdef"

URLS = [
    reverse("accounts:password_reset_confirm", args=[UID, RESET_TOKEN]),
    reverse("accounts:setup", args=[TOKEN]),
    reverse("accounts:verify", args=[TOKEN]),
    reverse("accounts:invite", args=[TOKEN]),
    reverse("workspaces:invite", args=[TOKEN]),
]
SECRETS = [UID, RESET_TOKEN, TOKEN]


def _gunicorn_conf():
    path = Path(__file__).resolve().parents[3] / "gunicorn.conf.py"
    spec = importlib.util.spec_from_file_location("gunicorn_conf_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("url", URLS)
def test_django_redact(url):
    out = redact(f'GET {url} HTTP/1.1" 200')
    assert not any(s in out for s in SECRETS), out
    assert "[redacted]" in out


@pytest.mark.parametrize("url", URLS)
def test_django_filter_on_log_record(url):
    rec = logging.LogRecord("django.request", logging.WARNING, __file__, 1, "Not Found: %s", (url,), None)
    assert RedactTokensFilter().filter(rec)
    out = rec.getMessage()
    assert not any(s in out for s in SECRETS), out


@pytest.mark.parametrize("url", URLS)
def test_gunicorn_access_log_atoms(url):
    conf = _gunicorn_conf()
    out = conf._TOKEN_PATHS.sub(
        lambda m: f"/{m.group(1)}/[redacted]" if m.group(1) else "/accounts/reset/[redacted]", url)
    assert not any(s in out for s in SECRETS), out

    class Parent:
        def atoms(self, *a):
            return {"U": url, "m": "GET", "H": "HTTP/1.1"}

    logger = conf.RedactingLogger.__new__(conf.RedactingLogger)
    from gunicorn import glogging

    orig = glogging.Logger.atoms
    glogging.Logger.atoms = lambda self, *a: Parent().atoms()
    try:
        atoms = logger.atoms(None, None, {}, 0)
    finally:
        glogging.Logger.atoms = orig
    assert not any(s in atoms["U"] + atoms["r"] for s in SECRETS), atoms
