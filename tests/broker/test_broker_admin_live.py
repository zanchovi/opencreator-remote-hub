"""BrokerAdmin against the real EMQX 5.8.9: ban + kick a connected client (PROTOCOL.md 1.5).

SKIPPED for now: apps.printers.broker_admin (the sync BrokerAdmin, a parallel ticket) does not exist yet.
Once it does the module-level skip lifts, but the body below must then be written against its real API.
"""
import importlib.util

import pytest

pytestmark = [
    pytest.mark.broker,
    pytest.mark.skipif(
        importlib.util.find_spec("apps.printers.broker_admin") is None,
        reason="apps.printers.broker_admin not implemented yet (parallel ticket); port this test once it lands",
    ),
]


@pytest.mark.skip(reason="TODO: write against apps.printers.broker_admin.BrokerAdmin once its API is final")
def test_ban_and_kick_live():
    ...
