"""Root URLconf: chosen by settings.ROLE (see urls_public.py, urls_admin.py)."""
from django.conf import settings

if settings.ROLE == "admin":
    from config.urls_admin import urlpatterns  # noqa: F401
else:
    from config.urls_public import urlpatterns  # noqa: F401
