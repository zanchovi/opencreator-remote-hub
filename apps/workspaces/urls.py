from django.urls import path

from apps.workspaces import views

app_name = "workspaces"
urlpatterns = [
    path("", views.workspace_list, name="list"),
    path("new/", views.create, name="create"),
    path("switch/", views.switch, name="switch"),
    path("invite/<str:token>/", views.invite_accept, name="invite"),
    path("<str:ws_id>/settings/", views.workspace_settings, name="settings"),
    path("<str:ws_id>/members/", views.members, name="members"),
    path("<str:ws_id>/members/invite/", views.member_invite, name="member_invite"),
    path("<str:ws_id>/members/<int:member_id>/role/", views.member_role, name="member_role"),
    path("<str:ws_id>/members/<int:member_id>/remove/", views.member_remove, name="member_remove"),
    path("<str:ws_id>/invites/<str:invite_id>/revoke/", views.invite_revoke, name="invite_revoke"),
    path("<str:ws_id>/leave/", views.leave, name="leave"),
]
