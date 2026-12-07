from django.urls import path

from . import views

app_name = "files"
urlpatterns = [
    path("", views.file_list, name="list"),
    path("table", views.file_table, name="table"),
    path("<str:file_id>/delete", views.file_delete, name="delete"),
    path("<str:file_id>/send", views.file_send, name="send"),
]
