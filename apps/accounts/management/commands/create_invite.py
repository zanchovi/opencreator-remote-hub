from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.core.exceptions import ValidationError

from apps.accounts.services import create_site_invite, invite_url


class Command(BaseCommand):
    help = "Create a single-use sign-up invite and print its link."

    def add_arguments(self, parser):
        parser.add_argument("--email", default=None, help="Only this email address may use the invite.")
        parser.add_argument("--days", type=int, default=7, help="Days until the invite expires (default 7).")

    def handle(self, *args, email=None, days=7, **options):
        if email:
            try:
                validate_email(email)
            except ValidationError:
                raise CommandError("--email is not a valid email address") from None
        if not 1 <= days <= 365:
            raise CommandError("--days must be between 1 and 365")
        token, invite = create_site_invite(None, email=email, days=days)
        self.stdout.write(f"Invite link (single use, expires in {days} days): {invite_url(token)}")
