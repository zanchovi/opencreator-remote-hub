from django.urls import path

from apps.dashboard import views

app_name = "dashboard"
urlpatterns = [
    path("", views.home, name="home"),
    path("printers/add/", views.add_printer, name="add_printer"),
    path("printers/add/confirm/", views.add_printer_confirm, name="add_printer_confirm"),
    path("printers/add/cancel/", views.add_printer_cancel, name="add_printer_cancel"),
    path("printers/<str:device_id>/", views.printer, name="printer"),
    path("printers/<str:device_id>/rename/", views.rename, name="rename"),
    path("printers/<str:device_id>/remove/", views.remove, name="remove"),
]
