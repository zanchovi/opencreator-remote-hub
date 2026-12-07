from django.urls import path

from apps.printers import api_views

urlpatterns = [
    path("devices/claims", api_views.create_claim, name="printers-claims"),
    path("devices/claims/<str:claim_id>/poll", api_views.poll_claim, name="printers-claim-poll"),
    path("devices/token", api_views.device_token, name="printers-device-token"),
    path("devices/self", api_views.device_self, name="printers-device-self"),
    path("mqtt/token", api_views.mqtt_token, name="printers-mqtt-token"),
]
