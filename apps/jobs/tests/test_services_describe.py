import pytest

from apps.jobs.models import Job
from apps.jobs.services import describe


@pytest.mark.parametrize("detail", [
    "not_sliced: the 3MF has no sliced G-code (Metadata/*.gcode)",
    "unsafe_gcode: not a 3MF with Metadata/*.gcode",  # agents before 0.1.1
])
def test_unsliced_3mf_is_explained(detail):
    text = describe(Job(status=Job.Status.FAILED, detail=detail))
    assert "isn't sliced" in text and "refuse" not in text


def test_unsafe_gcode_keeps_line_number():
    text = describe(Job(status=Job.Status.FAILED, detail="unsafe_gcode: line 12: RUN_SHELL_COMMAND (blocked)"))
    assert "refuse" in text and "(line 12)" in text
