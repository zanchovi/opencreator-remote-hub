from django.urls import path

from . import auth_views, views

app_name = "staff"
urlpatterns = [
    path("login/", auth_views.login_view, name="login"),
    path("verify/", auth_views.verify_view, name="verify"),
    path("enroll/", auth_views.enroll_view, name="enroll"),
    path("logout/", auth_views.logout_view, name="logout"),
    path("", views.overview, name="overview"),
    path("users/", views.users, name="users"),
    path("users/<str:user_id>/", views.user_detail, name="user_detail"),
    path("users/<str:user_id>/deactivate/", views.user_deactivate, name="user_deactivate"),
    path("users/<str:user_id>/reactivate/", views.user_reactivate, name="user_reactivate"),
    path("users/<str:user_id>/make-staff/", views.user_make_staff, name="user_make_staff"),
    path("users/<str:user_id>/remove-staff/", views.user_remove_staff, name="user_remove_staff"),
    path("users/<str:user_id>/send-reset/", views.user_send_reset, name="user_send_reset"),
    path("users/<str:user_id>/reset-link/", views.user_reset_link, name="user_reset_link"),
    path("invites/", views.invites, name="invites"),
    path("invites/<str:invite_id>/revoke/", views.invite_revoke, name="invite_revoke"),
    path("workspaces/", views.workspaces, name="workspaces"),
    path("workspaces/<str:workspace_id>/", views.workspace_detail, name="workspace_detail"),
    path("devices/", views.devices, name="devices"),
    path("devices/<str:device_id>/revoke/", views.device_revoke, name="device_revoke"),
    path("audit/", views.audit_log, name="audit"),
]
