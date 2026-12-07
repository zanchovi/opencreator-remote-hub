from django.urls import path

from . import blob_views

urlpatterns = [
    path("<path:key>", blob_views.blob, name="blob"),
]
