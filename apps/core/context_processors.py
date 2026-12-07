from django.conf import settings


def site(request):
    return {"site_name": settings.SITE_NAME, "site_url": settings.SITE_URL, "role": settings.ROLE,
            "email_enabled": settings.EMAIL_ENABLED, "app_version": settings.APP_VERSION}
