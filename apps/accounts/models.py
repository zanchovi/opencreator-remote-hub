from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.utils import timezone

from apps.core.ids import new_id


class UserManager(BaseUserManager):
    use_in_migrations = True

    def _create(self, email, password, **extra):
        if not email:
            raise ValueError("email is required")
        user = self.model(email=self.normalize_email(email).lower(), **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra):
        extra.setdefault("is_staff", False)
        extra.setdefault("is_superuser", False)
        return self._create(email, password, **extra)

    def create_superuser(self, email, password=None, **extra):
        extra["is_staff"] = True
        extra["is_superuser"] = True
        # Created by the operator on the server (createsuperuser), so the address is trusted: without this,
        # REQUIRE_EMAIL_VERIFICATION would lock the first admin out.
        extra.setdefault("email_verified_at", timezone.now())
        return self._create(email, password, **extra)


class User(AbstractBaseUser, PermissionsMixin):
    """Login by email. Every user gets a personal workspace at creation (workspaces.services.ensure_personal)."""

    id = models.CharField(primary_key=True, max_length=26, default=new_id, editable=False)
    email = models.EmailField(max_length=254, unique=True)  # stored lowercased
    display_name = models.CharField(max_length=80, blank=True)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)  # may use the staff portal (ROLE=admin, TOTP required)
    date_joined = models.DateTimeField(default=timezone.now)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    # Bumped whenever the user's MQTT access must be cut (PROTOCOL.md 1.5); part of the MQTT username.
    session_version = models.PositiveIntegerField(default=1)
    # Notification preferences (emails from the MQTT worker; only sent when SMTP is configured).
    notify_print_finished = models.BooleanField(default=True)
    notify_print_failed = models.BooleanField(default=True)
    notify_printer_offline = models.BooleanField(default=False)

    objects = UserManager()

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS: list[str] = []

    def __str__(self):
        return self.email

    @property
    def label(self) -> str:
        return self.display_name or self.email


class SiteInvite(models.Model):
    """Lets someone register when REGISTRATION=invite. Created by staff (or the CLI). Single use."""

    id = models.CharField(primary_key=True, max_length=26, default=new_id, editable=False)
    token_hash = models.CharField(max_length=64, unique=True)
    email = models.EmailField(max_length=254, blank=True)  # optional: restrict to this address
    created_by = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    used_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")


class SetupToken(models.Model):
    """One-time token printed to the log at first start while no staff user exists (/setup/)."""

    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
