"""Guard: every stylesheet has balanced braces (a bad merge once left
blocks unclosed and silently disabled all responsive rules)."""

import re
from pathlib import Path

import pytest

CSS = sorted(Path(__file__).resolve().parent.parent.joinpath("static/css").glob("*.css"))


@pytest.mark.parametrize("path", CSS, ids=lambda p: p.name)
def test_braces_balanced(path):
    text = re.sub(r"/\*.*?\*/", "", path.read_text(), flags=re.S)
    text = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', "", text)
    depth = 0
    for i, ch in enumerate(text):
        depth += (ch == "{") - (ch == "}")
        assert depth >= 0, f"unexpected }} at offset {i}"
    assert depth == 0, f"{depth} unclosed block(s)"
