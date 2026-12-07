from django.urls import path

from . import api_views

urlpatterns = [
    path("files", api_views.create_file, name="files-create"),
    path("files/<str:file_id>/complete", api_views.complete_file, name="files-complete"),
]
