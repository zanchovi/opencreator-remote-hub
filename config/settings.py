"""Settings for the OpenCreator Remote hub. All deploy-specific values come from env vars.

Two deployments of one image (pattern from a sibling Django project):
  ROLE=public  everything end users touch: sign-up/login, workspaces, printers, files, the agent
               API, JWKS. Staff routes are not mounted at all.
  ROLE=admin   the staff portal (TOTP required) + every public route. Reachable only over
               Tailscale (or 127.0.0.1 in docker compose). Nothing a user needs lives here.
Dev: DJANGO_DEBUG=1 with no DATABASE_URL uses SQLite and local blob storage.
"""

import os
from pathlib import Path

import dj_database_url
from csp.constants import NONCE
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def env(name, default=None, required=False):
    val = os.environ.get(name, default)
    if required and not val:
        raise ImproperlyConfigured(f"Missing required env var {name}")
    return val


def env_bool(name, default=False):
    return str(os.environ.get(name, "1" if default else "0")).lower() in {"1", "true", "yes", "on"}


def env_int(name, default):
    return int(env(name, str(default)))


DEBUG = env_bool("DJANGO_DEBUG", False)
TESTING = env_bool("DJANGO_TESTING", False)

# Generated secrets (MQTT signing keys, blob HMAC key, SECRET_KEY when unset) live here, mode 0700.
DATA_DIR = Path(env("DATA_DIR", str(BASE_DIR / "data")))

SECRET_KEY = env("DJANGO_SECRET_KEY", "dev-insecure-key-do-not-use" if (DEBUG or TESTING) else None)
if not SECRET_KEY:
    from apps.core.secrets import generated_secret_key  # writes DATA_DIR/secret_key (0600) once

    SECRET_KEY = generated_secret_key(DATA_DIR)
SECRET_KEY_FALLBACKS = [k for k in env("DJANGO_SECRET_KEY_FALLBACKS", "").split(",") if k]

SITE_NAME = env("SITE_NAME", "OpenCreator Remote")
SITE_URL = env("SITE_URL", "http://localhost:8000").rstrip("/")  # public origin: JWT iss, emails, add_url
ALLOWED_HOSTS = [h for h in env("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",") if h]
CSRF_TRUSTED_ORIGINS = [o for o in env("CSRF_TRUSTED_ORIGINS", SITE_URL if SITE_URL.startswith("https://") else "").split(",") if o]

# Client IP trust model (apps/core/clientip.py, ported from the store).
CLIENT_IP_MODE = env("CLIENT_IP_MODE", "direct" if (DEBUG or TESTING) else "proxy")
if CLIENT_IP_MODE not in {"cloudflare", "proxy", "direct"}:
    raise ImproperlyConfigured("CLIENT_IP_MODE must be cloudflare, proxy, or direct")
CLOUDFLARE_ORIGIN_SECRET = env("CLOUDFLARE_ORIGIN_SECRET", "")
if CLIENT_IP_MODE == "cloudflare" and len(CLOUDFLARE_ORIGIN_SECRET) < 32:
    raise ImproperlyConfigured("CLIENT_IP_MODE=cloudflare requires CLOUDFLARE_ORIGIN_SECRET (>= 32 chars)")
# Default trusts nothing: set it to your reverse proxy's exact address (red-team 2026-12-07: trusting a whole
# docker network lets clients behind its gateway spoof X-Forwarded-For).
TRUSTED_PROXY_CIDRS = [c for c in env("TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128" if (DEBUG or TESTING) else "").split(",") if c.strip()]
MAX_WORKSPACES_PER_USER = env_int("MAX_WORKSPACES_PER_USER", 10)        # shared workspaces a user can create
MAX_NEW_ACCOUNT_INVITES_PER_DAY = env_int("MAX_NEW_ACCOUNT_INVITES_PER_DAY", 200)  # hub-wide cap on invites to unknown emails

ROLE = env("ROLE", "admin" if (DEBUG or TESTING) else "public")
if ROLE not in {"public", "admin"}:
    raise ImproperlyConfigured("ROLE must be public or admin")
ADMIN_SITE_URL = env("ADMIN_SITE_URL", SITE_URL if ROLE == "admin" else "").rstrip("/")
STAFF_PATH = env("STAFF_PATH", "staff").strip("/")  # staff portal prefix on ROLE=admin (not a security control)

# Registration: open | invite | closed (site invites are created by staff).
REGISTRATION = env("REGISTRATION", "invite")
if REGISTRATION not in {"open", "invite", "closed"}:
    raise ImproperlyConfigured("REGISTRATION must be open, invite or closed")
# Require a verified email before login. Defaults on whenever SMTP is configured (set below, after EMAIL_ENABLED).
_REQUIRE_EMAIL_VERIFICATION_ENV = os.environ.get("REQUIRE_EMAIL_VERIFICATION")
# Abuse limits (security review 2026-12-07).
MAX_DEVICES_PER_WORKSPACE = env_int("MAX_DEVICES_PER_WORKSPACE", 50)   # also keeps user JWTs under the 64 KB packet cap
WORKSPACE_QUOTA_MB = env_int("WORKSPACE_QUOTA_MB", 10240)            # stored + pending file bytes per workspace
MAX_PENDING_UPLOADS = env_int("MAX_PENDING_UPLOADS", 5)               # per workspace

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_otp",
    "django_otp.plugins.otp_totp",
    "django_otp.plugins.otp_static",
    "axes",
    "csp",
    "storages",
    "apps.core",
    "apps.accounts",
    "apps.workspaces",
    "apps.printers",
    "apps.files",
    "apps.jobs",
    "apps.mqttbridge",
    "apps.dashboard",
    "apps.staff",
]
# NOTE: django.contrib.admin is intentionally NOT installed; staff use apps.staff on ROLE=admin.

MIDDLEWARE = [
    "apps.core.middleware.CloudflareOriginMiddleware",  # first: gate + mark before anything reads client IP
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django_otp.middleware.OTPMiddleware",
    "apps.core.middleware.LargeBodyGuardMiddleware",
    "apps.core.middleware.RejectNulBytesMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "apps.workspaces.middleware.CurrentWorkspaceMiddleware",  # request.workspace / request.membership
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "csp.middleware.CSPMiddleware",
    "apps.core.middleware.SecurityHeadersMiddleware",
    "axes.middleware.AxesMiddleware",  # must be last
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "csp.context_processors.nonce",
                "apps.core.context_processors.site",
                "apps.workspaces.context_processors.workspaces",
            ],
        },
    },
]

if env("DATABASE_URL"):
    DATABASES = {"default": dj_database_url.parse(env("DATABASE_URL"), conn_max_age=60)}
else:
    DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": DATA_DIR / "hub.sqlite3"}}

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache"
        if TESTING
        else "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "django_cache",
        "OPTIONS": {"MAX_ENTRIES": 100_000},
    }
}

AUTH_USER_MODEL = "accounts.User"
AUTHENTICATION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",
    "django.contrib.auth.backends.ModelBackend",
]
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
]
LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "dashboard:home"
LOGOUT_REDIRECT_URL = "accounts:login"
PASSWORD_RESET_TIMEOUT = 3600

AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = 1  # hours
AXES_LOCKOUT_PARAMETERS = [["username", "ip_address"]]
AXES_RESET_ON_SUCCESS = True
AXES_USERNAME_FORM_FIELD = "username"
AXES_CLIENT_IP_CALLABLE = "apps.core.ratelimit.client_ip"
AXES_LOCKOUT_CALLABLE = "apps.accounts.auth.lockout_response"

OTP_TOTP_ISSUER = env("OTP_TOTP_ISSUER", SITE_NAME)
OTP_TOTP_THROTTLE_FACTOR = 1

SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_AGE = env_int("SESSION_COOKIE_AGE", 14 * 86400)  # end users stay signed in two weeks
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
_secure = not DEBUG and not TESTING and SITE_URL.startswith("https://")
SESSION_COOKIE_SECURE = _secure
CSRF_COOKIE_SECURE = _secure
SESSION_COOKIE_NAME = "__Host-session" if _secure else "sessionid"
CSRF_COOKIE_NAME = "__Host-csrftoken" if _secure else "csrftoken"

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = _secure
# EMQX fetches the JWKS from the web container over the internal network (plain http).
SECURE_REDIRECT_EXEMPT = [r"^healthz$", r"^\.well-known/jwks\.json$"]
SECURE_HSTS_SECONDS = 31536000 if _secure else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = False  # self-hosters may share a parent domain
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"

# --- MQTT / broker (docs/PROTOCOL.md sections 1, 2, 8) ---------------------------------------
MQTT_URL = env("MQTT_URL", "wss://localhost/mqtt")            # what agents are told
MQTT_WS_URL = env("MQTT_WS_URL", MQTT_URL)                    # what browsers connect to (CSP connect-src)
TOPIC_PREFIX = env("TOPIC_PREFIX", "ocr/v1")
HUB_MQTT_HOST = env("HUB_MQTT_HOST", "emqx")                  # the hub's own connection (internal network)
HUB_MQTT_PORT = env_int("HUB_MQTT_PORT", 1883)
HUB_MQTT_TLS = env_bool("HUB_MQTT_TLS", False)
HUB_INSTANCE = env("HUB_INSTANCE", ROLE)
EMQX_API_URL = env("EMQX_API_URL", "http://emqx:18083").rstrip("/")
EMQX_API_KEY = env("EMQX_API_KEY", "")
EMQX_API_SECRET = env("EMQX_API_SECRET", "")
USER_MQTT_TTL_S = env_int("USER_MQTT_TTL_S", 900)
DEVICE_MQTT_TTL_S = env_int("DEVICE_MQTT_TTL_S", 3600)
HUB_MQTT_TTL_S = env_int("HUB_MQTT_TTL_S", 3600)
CLAIM_TTL_S = 600

# --- Files -------------------------------------------------------------------------------------
STORAGE_BACKEND = env("STORAGE_BACKEND", "s3" if env("S3_BUCKET") else "local")
S3_ENDPOINT = env("S3_ENDPOINT", "")
S3_PUBLIC_ENDPOINT = env("S3_PUBLIC_ENDPOINT", S3_ENDPOINT)   # browser/printer-reachable host URLs are signed for
S3_BUCKET = env("S3_BUCKET", "")
S3_ACCESS_KEY = env("S3_ACCESS_KEY", "")
S3_SECRET_KEY = env("S3_SECRET_KEY", "")
S3_REGION = env("S3_REGION", "auto")
MAX_FILE_MB = env_int("MAX_FILE_MB", 512)
UPLOAD_URL_TTL_S = env_int("UPLOAD_URL_TTL_S", 900)
JOB_URL_TTL_S = max(60, min(env_int("JOB_URL_TTL_S", 900), 3600))

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        if (DEBUG or TESTING)
        else "whitenoise.storage.CompressedManifestStaticFilesStorage"
    },
}
MEDIA_ROOT = DATA_DIR / "media"
MEDIA_URL = "/_media_disabled/"
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

DATA_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024

# --- Email (SMTP, e.g. Amazon SES; optional) -----------------------------------------------------
EMAIL_HOST = env("EMAIL_HOST", "")
EMAIL_ENABLED = bool(EMAIL_HOST) or env("EMAIL_BACKEND", "") != ""
EMAIL_BACKEND = env(
    "EMAIL_BACKEND",
    "django.core.mail.backends.smtp.EmailBackend"
    if (EMAIL_HOST and not TESTING)
    else "django.core.mail.backends.console.EmailBackend",
)
EMAIL_PORT = env_int("EMAIL_PORT", 587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
EMAIL_TIMEOUT = 15
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", f"{SITE_NAME} <noreply@localhost>")
STAFF_EMAIL = env("STAFF_EMAIL", "")  # lockout alerts, server errors
REQUIRE_EMAIL_VERIFICATION = (
    env_bool("REQUIRE_EMAIL_VERIFICATION") if _REQUIRE_EMAIL_VERIFICATION_ENV is not None else EMAIL_ENABLED
)

APP_VERSION = env("APP_VERSION", "dev")

# --- Backups (manage.py backup; k8s/components/backup, compose "backup" service) -----------------------
# Encrypted with age to these public keys (comma-separated "age1..."); the private key never touches the server.
BACKUP_AGE_RECIPIENTS = [r.strip() for r in env("BACKUP_AGE_RECIPIENTS", "").split(",") if r.strip()]
BACKUP_TARGET = env("BACKUP_TARGET", "s3" if STORAGE_BACKEND == "s3" else "local")   # s3 | local
BACKUP_S3_PREFIX = env("BACKUP_S3_PREFIX", "_backups/")    # in S3_BUCKET; uploads (w/...) never collide with it
BACKUP_LOCAL_DIR = Path(env("BACKUP_LOCAL_DIR", str(DATA_DIR.parent / "backups")))
BACKUP_KEEP_DAYS = env_int("BACKUP_KEEP_DAYS", 14)
if BACKUP_TARGET not in {"s3", "local"}:
    raise ImproperlyConfigured("BACKUP_TARGET must be s3 or local")

_ws_origin = MQTT_WS_URL.split("/", 3)[:3]
MQTT_WS_ORIGIN = "/".join(_ws_origin) if len(_ws_origin) == 3 else ""
CONTENT_SECURITY_POLICY = {
    "DIRECTIVES": {
        "default-src": ["'none'"],
        "script-src": ["'self'", NONCE],
        "connect-src": ["'self'"]
        + ([MQTT_WS_ORIGIN] if MQTT_WS_ORIGIN else [])
        + ([S3_PUBLIC_ENDPOINT] if S3_PUBLIC_ENDPOINT else []),
        "img-src": ["'self'", "data:"],
        "style-src": ["'self'"],
        "font-src": ["'self'"],
        "form-action": ["'self'"],
        "frame-ancestors": ["'none'"],
        "base-uri": ["'none'"],
        "object-src": ["'none'"],
    },
}

LANGUAGE_CODE = "en-us"
TIME_ZONE = env("TIME_ZONE", "UTC")
USE_I18N = True
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "filters": {"redact_tokens": {"()": "apps.core.logging.RedactTokensFilter"}},
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "plain", "filters": ["redact_tokens"]},
    },
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        "audit": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
    },
}
