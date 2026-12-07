"""apps.mqttbridge (the MQTT worker) against the real EMQX conformance stack.

SKIPPED: the old test drove the async HubMqtt with an in-memory SQLAlchemy DB. The Django worker needs a
Django database (pytest-django) plus a hub token minted by the app, which the standalone conformance
stack does not provide, and its own tests live in apps/mqttbridge/tests. The worker's real-broker path
(hub token, cmd publish, resp/conn handling) is covered by the end-to-end run (tests/e2e/run.sh).
"""
import pytest

pytestmark = [
    pytest.mark.broker,
    pytest.mark.skip(reason="apps.mqttbridge needs a Django DB + app-minted hub token; covered by tests/e2e instead"),
]


def test_hub_publishes_and_tracks():
    ...


def test_hub_token_refresh_reconnects():
    ...
