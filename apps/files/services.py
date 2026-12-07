"""File lifecycle: completing an upload, deleting, and purging stale pending uploads (PROTOCOL.md 6.1, 6.2)."""
import logging
from datetime import timedelta

from django.utils import timezone

from .models import File
from .storage import get_storage

log = logging.getLogger(__name__)

PENDING_MAX_AGE = timedelta(hours=24)
# Completion closes an hour before purging starts, so purge_pending never deletes the object of a file that is
# being completed at the same moment.
COMPLETE_WINDOW = PENDING_MAX_AGE - timedelta(hours=1)


def complete_upload(f: File) -> str:
    """HEAD the object and mark the file complete if its size matches. Returns "complete", "not_uploaded",
    "expired" (too old to complete; purge_pending will remove it), "size_mismatch" (object and row deleted) or
    "gone" (the row vanished meanwhile). Idempotent."""
    if f.status == File.Status.COMPLETE:
        return "complete"
    if f.created_at < timezone.now() - COMPLETE_WINDOW:
        return "expired"
    storage = get_storage()
    size = storage.head_size(f.storage_key)
    if size is None:
        return "not_uploaded"
    if size != f.size:
        storage.delete(f.storage_key)
        File.objects.filter(pk=f.pk, status=File.Status.PENDING).delete()
        return "size_mismatch"
    # Conditional update: a concurrent complete is harmless, a concurrent purge/delete wins.
    if File.objects.filter(pk=f.pk).exclude(status=File.Status.COMPLETE).update(status=File.Status.COMPLETE):
        return "complete"
    return "complete" if File.objects.filter(pk=f.pk, status=File.Status.COMPLETE).exists() else "gone"


def delete_file(f: File) -> None:
    """Delete the object, then the row. A missing object is fine; jobs keep their filename (file -> NULL)."""
    get_storage().delete(f.storage_key)
    File.objects.filter(pk=f.pk).delete()


def purge_pending() -> int:
    """Delete pending files older than 24 h and their objects. Returns the number of rows removed.
    Called periodically by the MQTT worker."""
    cutoff = timezone.now() - PENDING_MAX_AGE
    stale = list(File.objects.filter(status=File.Status.PENDING, created_at__lt=cutoff)
                 .values_list("id", "storage_key"))
    storage = get_storage()
    purged = 0
    for file_id, key in stale:
        try:
            storage.delete(key)
        except Exception:
            log.exception("purge: deleting the object of pending file %s failed; will retry next run", file_id)
            continue
        # Re-check status: the upload may have been completed since the select.
        deleted, _ = File.objects.filter(pk=file_id, status=File.Status.PENDING).delete()
        purged += 1 if deleted else 0
    if purged:
        log.info("purged %d stale pending uploads", purged)
    return purged
