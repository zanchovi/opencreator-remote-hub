"""Admin deployment (ROLE=admin, reachable only over Tailscale or localhost): the staff portal plus every
public route, so staff can see what users see."""
from django.conf import settings
from django.urls import include, path

from config.urls_public import urlpatterns as public_urlpatterns

urlpatterns = [
    path(f"{settings.STAFF_PATH}/", include("apps.staff.urls")),  # namespace "staff"
    *public_urlpatterns,
]
