from django.urls import path

from apps.printers import api_views

urlpatterns = [
    path("", api_views.jwks, name="jwks"),
]
