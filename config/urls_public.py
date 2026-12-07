"""Everything end users and printers need (ROLE=public). No staff routes exist here at all."""
from django.urls import include, path

from apps.core import views as core_views

urlpatterns = [
    path("healthz", core_views.healthz, name="healthz"),
    path(".well-known/jwks.json", include("apps.printers.jwks_urls")),       # printers: JWKS for the broker
    path("api/v1/", include("apps.printers.api_urls")),                      # printers: agent API + /mqtt/token
    path("api/v1/", include("apps.files.api_urls")),                         # files: upload init/complete (JSON)
    path("blob/", include("apps.files.blob_urls")),                          # files: local signed blobs
    path("accounts/", include("apps.accounts.urls")),                        # namespace "accounts"
    path("w/", include("apps.workspaces.urls")),                             # namespace "workspaces"
    path("files/", include("apps.files.urls")),                              # namespace "files"
    path("jobs/", include("apps.jobs.urls")),                                # namespace "jobs"
    path("", include("apps.dashboard.urls")),                                # namespace "dashboard"
]
