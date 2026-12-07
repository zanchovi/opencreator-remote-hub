import os
import sys
from pathlib import Path

import pytest

# apps.printers.acl is pure Python (no Django setup needed); make the repo root importable.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def pytest_collection_modifyitems(config, items):
    if os.environ.get("OCR_BROKER_TEST") == "1":
        return
    skip = pytest.mark.skip(reason="broker conformance tests need OCR_BROKER_TEST=1 (run tests/broker/run.sh)")
    for item in items:
        if "broker" in item.keywords:
            item.add_marker(skip)


def pytest_configure(config):
    config.addinivalue_line("markers", "broker: needs the EMQX conformance stack (OCR_BROKER_TEST=1)")
