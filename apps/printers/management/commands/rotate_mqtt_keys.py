"""Rotate the MQTT signing key (PROTOCOL.md 1.1): the new key is published in the JWKS now and signs after 600 s."""
from datetime import datetime, timezone

from django.core.management.base import BaseCommand

from apps.printers.keys import get_keystore


class Command(BaseCommand):
    help = "Create a new MQTT signing key; it is published now and used for signing after 600 s."

    def handle(self, *args, **options):
        kid, activate_after = get_keystore().rotate()
        when = datetime.fromtimestamp(activate_after, timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
        self.stdout.write(f"new MQTT signing key {kid}: published now, signs from {when}")
