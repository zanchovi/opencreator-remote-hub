"""purge_pending: pending uploads older than 24 h go, objects included."""
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.files.models import File
from apps.files.services import purge_pending
from apps.files.storage import get_storage

pytestmark = pytest.mark.django_db


def test_purge_pending(make_workspace, make_file, monkeypatch):
    ws = make_workspace()
    old = make_file(ws, filename="old.gcode", status=File.Status.PENDING)
    fresh = make_file(ws, filename="fresh.gcode", status=File.Status.PENDING)
    done = make_file(ws, filename="done.gcode")
    File.objects.filter(pk__in=[old.pk, done.pk]).update(created_at=timezone.now() - timedelta(hours=25))
    storage = get_storage()
    assert storage.path_for(old.storage_key).exists()

    assert purge_pending() == 1
    assert set(File.objects.values_list("id", flat=True)) == {fresh.id, done.id}
    assert not storage.path_for(old.storage_key).exists()
    assert storage.path_for(done.storage_key).exists()
    assert purge_pending() == 0


def test_purge_keeps_row_when_object_delete_fails(make_workspace, make_file, monkeypatch):
    ws = make_workspace()
    f = make_file(ws, status=File.Status.PENDING)
    File.objects.filter(pk=f.pk).update(created_at=timezone.now() - timedelta(hours=25))
    storage = get_storage()

    def boom(key):
        raise OSError("storage down")

    monkeypatch.setattr(storage, "delete", boom)
    assert purge_pending() == 0
    assert File.objects.filter(pk=f.pk).exists()               # retried next run
    monkeypatch.undo()
    assert purge_pending() == 1
