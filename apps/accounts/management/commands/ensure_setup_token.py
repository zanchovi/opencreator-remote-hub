from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.urls import reverse

from apps.accounts.models import SetupToken, User
from apps.core.ids import random_token, sha256_hex


class Command(BaseCommand):
    help = "While no staff user exists, replace the one-time setup token and print the link to create the admin."

    def handle(self, *args, **options):
        if User.objects.filter(is_staff=True).exists():
            return
        token = random_token()
        with transaction.atomic():
            SetupToken.objects.all().delete()
            SetupToken.objects.create(token_hash=sha256_hex(token))
        # Written to the command's own output, not through logging: the log filter would redact the token.
        url = f"{settings.SITE_URL}{reverse('accounts:setup', args=[token])}"
        self.stdout.write(self.style.WARNING(f"First start: create the admin at {url}"))
