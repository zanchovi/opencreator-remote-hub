"""status_label / status_tone / describe: one plain vocabulary for job statuses on every page."""
import pytest

from apps.jobs.models import Job
from apps.jobs.services import FAILURES, UNKNOWN_FAILURE, describe, status_label, status_tone


def job(status, detail=""):
    return Job(status=status, detail=detail)


@pytest.mark.parametrize("status,label,tone", [
    ("sent", "Sent", "info"), ("accepted", "Waiting to start", "info"), ("downloading", "Downloading", "info"),
    ("stored", "On the printer", "ok"), ("queued", "In the printer's queue", "ok"), ("printing", "Printing", "ok"),
    ("rejected", "Failed", "danger"), ("failed", "Failed", "danger"),
])
def test_labels_and_tones(status, label, tone):
    assert status_label(job(status, "busy: x")) == label
    assert status_tone(job(status)) == tone


def test_every_status_is_described():
    for status in Job.Status.values:
        text = describe(job(status, "internal: x"))
        assert text and text.endswith(".") and text[0].isupper()


@pytest.mark.parametrize("code", ["busy", "disabled", "offline", "timeout", "expired", "bad_response",
                                  "blocked_destination", "too_large", "checksum", "unsafe_gcode", "quota", "no_space",
                                  "moonraker", "internal", "rejected"])
def test_every_error_code_has_a_sentence(code):
    assert code in FAILURES
    for status in ("failed", "rejected"):
        text = describe(job(status, f"{code}: whatever the printer said"))
        assert text != UNKNOWN_FAILURE and "whatever" not in text and "{" not in text


def test_busy_suggests_the_queue():
    assert describe(job("rejected", "busy: printer is printing")) == (
        "The printer was busy printing. Try 'Add to printer queue'.")


def test_unsafe_gcode_names_the_line():
    assert describe(job("failed", "unsafe_gcode: line 1234: M104 (S400 exceeds maximum 300)")) == (
        "The file contains commands this printer is set to refuse (line 1234). Re-slice it or check its custom G-code.")
    # An unsliced 3MF (reported as unsafe_gcode by agents before 0.1.1) is explained as such, not as refused commands.
    assert describe(job("failed", "unsafe_gcode: not a 3MF with Metadata/*.gcode")).startswith("This 3MF isn't sliced")


@pytest.mark.parametrize("detail", ["", "weird", "nope: <script>alert(1)</script>", "unknown: no error details"])
def test_unknown_or_missing_code(detail):
    assert describe(job("failed", detail)) == UNKNOWN_FAILURE


def test_timeout_and_offline_details_from_the_hub():
    from apps.jobs.services import OFFLINE_DETAIL
    from apps.mqttbridge.handlers import TIMEOUT_DETAIL
    assert describe(job("failed", TIMEOUT_DETAIL)).startswith("The printer stopped answering.")
    assert describe(job("failed", OFFLINE_DETAIL)).startswith("The printer is offline.")
