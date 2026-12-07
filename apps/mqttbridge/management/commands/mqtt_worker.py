import logging
import signal

from django.core.management.base import BaseCommand

from apps.mqttbridge.worker import Worker

log = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Hub MQTT worker: tracks printer state, moves jobs, sends notification emails (PROTOCOL.md 6.2)."

    def handle(self, *args, **options):
        worker = Worker()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: worker.stop())
        log.info("mqtt_worker starting")
        worker.run()
        log.info("mqtt_worker stopped")
