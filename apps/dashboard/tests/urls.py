"""Test URLconf: the real dashboard routes plus stand-ins for the URL names base.html links to, so these tests
don't depend on the accounts/workspaces/files/jobs views."""
from django.http import HttpResponse
from django.urls import include, path


def stub(request, *args, **kwargs):
    return HttpResponse("stub")


def _ns(name, routes):
    return include((routes, name), namespace=name)


urlpatterns = [
    path("accounts/", _ns("accounts", [
        path("login/", stub, name="login"), path("logout/", stub, name="logout"),
        path("settings/", stub, name="settings"), path("signup/", stub, name="signup"),
    ])),
    path("w/", _ns("workspaces", [
        path("", stub, name="list"), path("switch/", stub, name="switch"),
        path("<str:ws_id>/members/", stub, name="members"),
    ])),
    path("files/", _ns("files", [path("", stub, name="list")])),
    path("jobs/", _ns("jobs", [path("", stub, name="list")])),
    path("", include("apps.dashboard.urls")),
]
