"""Generated secrets and placeholder detection."""

import os
import secrets as _secrets
import string
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

_ALPHABET = string.ascii_letters + string.digits + "!#$%&()*+,-./:;<=>?@[]^_{|}~"
PLACEHOLDER_SETTINGS = (
    "SECRET_KEY",
    "EMQX_API_KEY",
    "EMQX_API_SECRET",
    "S3_SECRET_KEY",
    "EMAIL_HOST_PASSWORD",
    "CLOUDFLARE_ORIGIN_SECRET",
    "DATABASE_URL",
)


def _read_or_create(path: Path, make) -> bytes:
    """Return the file's bytes, creating it (0600, in a 0700 dir) atomically with make() if absent.
    Concurrent first-starts race on os.link: the loser reads the winner's file."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass  # not ours to chmod (e.g. a mounted volume); the file itself is still 0600
    try:
        return _read(path)
    except FileNotFoundError:
        pass
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # mkstemp creates 0600
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(make())
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)  # atomic, and fails rather than overwrite if another worker won
        except FileExistsError:
            pass
    finally:
        os.unlink(tmp)
    return _read(path)


def _read(path: Path) -> bytes:
    data = path.read_bytes()
    if not data:
        raise ImproperlyConfigured(f"{path.name} exists but is empty")
    return data


def generated_secret_key(data_dir) -> str:
    """Read or create data_dir/secret_key (50 random chars, file 0600, dir 0700)."""
    make = lambda: "".join(_secrets.choice(_ALPHABET) for _ in range(50)).encode()  # noqa: E731
    return _read_or_create(Path(data_dir) / "secret_key", make).decode().strip()


def ensure_secret_file(path, nbytes: int) -> bytes:
    """Read or create a binary secret of nbytes random bytes (file 0600, dir 0700)."""
    data = _read_or_create(Path(path), lambda: _secrets.token_bytes(nbytes))
    if len(data) != nbytes:
        raise ImproperlyConfigured(f"{Path(path).name} has {len(data)} bytes, expected {nbytes}")
    return data


def check_placeholder_secrets() -> None:
    """Refuse to start with a 'change-me' placeholder in a secret setting. Skipped under TESTING."""
    if getattr(settings, "TESTING", False):
        return
    # DATABASE_URL is read straight from the environment by settings.py (it is not a Django setting itself).
    value = lambda n: getattr(settings, n, "") or os.environ.get(n, "")  # noqa: E731
    bad = [n for n in PLACEHOLDER_SETTINGS if "change-me" in str(value(n)).lower()]
    if bad:
        raise ImproperlyConfigured(f"Placeholder value ('change-me') still set for: {', '.join(bad)}")
