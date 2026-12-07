import uuid

import pytest

from apps.files.tests.fixtures import *  # noqa: F401,F403


@pytest.fixture
def published(monkeypatch):
    """Records publish_cmd calls instead of talking to the broker; honours the caller's msg_id like the real one."""
    calls = []

    def fake(device_id, type_, data, msg_id=None):
        cmd_id = msg_id or uuid.uuid4().hex
        calls.append({"device_id": device_id, "type": type_, "data": data, "id": cmd_id})
        return cmd_id

    monkeypatch.setattr("apps.printers.publish.publish_cmd", fake)
    return calls
