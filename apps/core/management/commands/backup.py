"""Encrypted backup of the database and DATA_DIR to S3/R2 or a local directory (apps/core/backup.py)."""
from django.core.management.base import BaseCommand, CommandError

from apps.core.backup import BackupConfig, BackupError, run_backup


def _human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{n} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


class Command(BaseCommand):
    help = ("Write an age-encrypted backup (database dump + DATA_DIR) to BACKUP_TARGET, then delete backups older "
            "than --keep-days (always keeping the 3 newest).")

    def add_arguments(self, parser):
        parser.add_argument("--keep-days", type=int, default=None,
                            help="Delete backups older than this many days (default: BACKUP_KEEP_DAYS).")
        parser.add_argument("--dry-run", action="store_true",
                            help="Build and encrypt the archive, report its size; no upload, no prune.")

    def handle(self, *args, keep_days=None, dry_run=False, **options):
        try:
            result = run_backup(BackupConfig.from_settings(keep_days=keep_days), dry_run=dry_run)
        except BackupError as e:
            raise CommandError(f"backup failed: {e}") from None
        except Exception as e:  # one clear line, no traceback; messages carry no credentials
            raise CommandError(f"backup failed: {type(e).__name__}: {' '.join(str(e).split())}") from None
        prefix = "backup dry run" if dry_run else "backup ok"
        line = f"{prefix}: {result.name} {_human(result.size)} ({result.size} bytes) in {result.duration_s:.1f}s"
        if not dry_run:
            line += f", pruned {len(result.pruned)}"
        self.stdout.write(line)
