import os

import pytest


def pytest_collection_modifyitems(config, items):
    if os.environ.get("OCR_E2E") == "1":
        return
    skip = pytest.mark.skip(reason="end-to-end tests need OCR_E2E=1 (run tests/e2e/run.sh)")
    for item in items:
        if "e2e" in item.keywords:
            item.add_marker(skip)


def pytest_configure(config):
    config.addinivalue_line("markers", "e2e: needs the full E2E docker stack (OCR_E2E=1)")
