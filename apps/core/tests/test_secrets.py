import os
import stat

import pytest
from django.core.exceptions import ImproperlyConfigured

from apps.core.secrets import check_placeholder_secrets, ensure_secret_file, generated_secret_key


def mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_generated_secret_key_creates_and_reuses(tmp_path):
    d = tmp_path / "data"
    key = generated_secret_key(d)
    assert len(key) == 50
    assert mode(d) == 0o700 and mode(d / "secret_key") == 0o600
    assert generated_secret_key(d) == key
    assert [p.name for p in d.iterdir()] == ["secret_key"]  # no temp files left


def test_generated_keys_differ(tmp_path):
    assert generated_secret_key(tmp_path / "a") != generated_secret_key(tmp_path / "b")


def test_empty_secret_file_is_an_error(tmp_path):
    (tmp_path / "secret_key").write_bytes(b"")
    with pytest.raises(ImproperlyConfigured):
        generated_secret_key(tmp_path)


def test_ensure_secret_file(tmp_path):
    p = tmp_path / "keys" / "blob.key"
    data = ensure_secret_file(p, 32)
    assert len(data) == 32 and mode(p) == 0o600 and mode(p.parent) == 0o700
    assert ensure_secret_file(p, 32) == data
    with pytest.raises(ImproperlyConfigured):
        ensure_secret_file(p, 16)


def test_placeholder_check_skipped_when_testing(settings):
    settings.TESTING = True
    settings.EMQX_API_KEY = "change-me"
    check_placeholder_secrets()


@pytest.mark.parametrize("name", ["SECRET_KEY", "EMQX_API_KEY", "EMQX_API_SECRET", "S3_SECRET_KEY",
                                  "EMAIL_HOST_PASSWORD", "CLOUDFLARE_ORIGIN_SECRET", "DATABASE_URL"])
def test_placeholder_rejected(settings, name):
    settings.TESTING = False
    setattr(settings, name, "xx-Change-Me-xx")
    with pytest.raises(ImproperlyConfigured, match=name):
        check_placeholder_secrets()


def test_database_url_placeholder_from_env_rejected(settings, monkeypatch):
    settings.TESTING = False
    monkeypatch.setenv("DATABASE_URL", "postgres://ocr:change-me@postgres:5432/ocr")
    with pytest.raises(ImproperlyConfigured, match="DATABASE_URL"):
        check_placeholder_secrets()


def test_real_values_pass(settings):
    settings.TESTING = False
    settings.EMQX_API_KEY = "abc"
    check_placeholder_secrets()
