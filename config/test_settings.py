import os
import tempfile

os.environ["DJANGO_TESTING"] = "1"
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="ocr-hub-test-"))

from config.settings import *  # noqa: E402,F401,F403

PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]  # speed only
CLIENT_IP_MODE = "proxy"
EMQX_API_KEY = "test"
EMQX_API_SECRET = "test"
