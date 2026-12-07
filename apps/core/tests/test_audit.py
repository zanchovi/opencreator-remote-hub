"""audit() keeps its log line and also stores an AuditEvent row: after the
commit, never from rolled-back work, never raising, never with an email
address or a long token in it."""

import logging
from datetime import timedelta
from unittest import mock

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.db import DatabaseError, transaction
from django.utils import timezone

from apps.core import audit as audit_module
from apps.core.audit import REDACTED, audit, scrub
from apps.core.models import AuditEvent, RateCounter

TOKEN = "AbC_def-123456789012345678901234567890"


@pytest.fixture(autouse=True)
def _fresh_failure_flag():
    audit_module._failing = False
    cache.clear()  # the per-minute counters
    yield
    audit_module._failing = False
    cache.clear()


@pytest.fixture
def audit_log(caplog):
    """The `audit` logger does not propagate, so caplog's handler goes on it directly."""
    logger = logging.getLogger("audit")
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger="audit")
    yield caplog
    logger.removeHandler(caplog.handler)


def _events():
    return list(AuditEvent.objects.order_by("pk").values_list("event", "fields"))


# -- what is stored ---------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_audit_outside_a_transaction_stores_the_event_at_once(settings, audit_log):
    settings.ROLE = "admin"
    audit("printer_update", printer=7, relinked=False, note=None)
    row = AuditEvent.objects.get()
    assert row.event == "printer_update"
    assert row.fields == {"printer": "7", "relinked": "False", "note": "None"}
    assert row.role == "admin" and row.created_at is not None
    assert "event=printer_update note=None printer=7 relinked=False" in audit_log.text


@pytest.mark.django_db(transaction=True)
def test_long_values_and_event_names_are_cut_to_fit():
    audit("e" * 200, ids=",".join(["12345"] * 100), **{"k" * 200: 1})
    row = AuditEvent.objects.get()
    assert row.event == "e" * 60
    assert len(row.fields["ids"]) == 300
    assert list(row.fields) == ["ids", "k" * 60]


@pytest.mark.django_db(transaction=True)
def test_emails_and_long_tokens_are_redacted_in_the_row_only(audit_log):
    audit("oops", email="Buyer@Example.com", inline="sent to a@b.co today", token=TOKEN,
          path=f"/d/{TOKEN}/", ip="a" * 64, short="abc123", ids="1,2,3", sha256="b" * 64,
          slug="a-very-long-product-slug-that-runs-past-thirty-two-characters", product="owner@example.com")
    fields = AuditEvent.objects.get().fields
    assert fields == {
        "email": REDACTED, "inline": REDACTED, "token": REDACTED, "path": REDACTED, "ip": "a" * 12 + "…",
        "short": "abc123", "ids": "1,2,3", "sha256": "b" * 64,
        "slug": "a-very-long-product-slug-that-runs-past-thirty-two-characters", "product": REDACTED,
    }  # fmt: skip
    assert "short=abc123" in audit_log.text  # the log line is what the caller wrote, as before


@pytest.mark.parametrize("value, kept", [
    ("plain words", True), ("a" * 31, True), ("a" * 32, False), ("x" * 31 + " " + "y" * 31, True),
    ("user@example.com", False), ("@handle", True), ("3@", True), (12345, True),
    ("123e4567-e89b-12d3-a456-426614174000", True),  # a public id, exactly: kept
    ("123e4567e89b12d3a456426614174000", False), ("/d/123e4567-e89b-12d3-a456-426614174000/", False),
    ("123e4567-e89b-12d3-a456-426614174000-extra", False), ("f" * 63, False), ("f" * 65, False),
    ("g" * 64, False), (f"/d/{'f' * 64}/", False),
])  # fmt: skip
def test_scrub(value, kept):
    assert scrub(value) == (str(value) if kept else REDACTED)


@pytest.mark.parametrize("value", ["f" * 64, "0123456789abcdefABCDEF" + "0" * 42])
def test_scrub_keeps_the_start_of_a_keyed_hash(value):
    """Enough to see that two rows are about the same address or IP, not enough to be the hash."""
    assert scrub(value) == value[:12] + "…"
    assert scrub(value, "ip") == value[:12] + "…"


LONG_SLUG = "articulated-dragon-with-forty-two-segments-v2"


@pytest.mark.parametrize("key, plain", [
    ("slug", True), ("file_slugs", True), ("sha256", True),
    ("token", False), ("slugs_token", False), ("product", False), ("sha", False), (None, False), (7, False),
])  # fmt: skip
def test_scrub_leaves_slugs_and_checksums_alone_by_field_name(key, plain):
    assert scrub(LONG_SLUG, key) == (LONG_SLUG if plain else REDACTED)
    assert scrub(f"{LONG_SLUG},{LONG_SLUG}", key) == (f"{LONG_SLUG},{LONG_SLUG}" if plain else REDACTED)
    assert scrub("e" * 64, key) == ("e" * 64 if plain else "e" * 12 + "…")
    # Still never an email address, and still cut to fit.
    assert scrub(f"{LONG_SLUG} for buyer@example.com", key) == REDACTED
    assert len(scrub(LONG_SLUG * 20, key)) == (300 if plain else len(REDACTED))


def test_scrub_examines_only_the_first_two_thousand_characters():
    padding = "x " * 1000  # 2000 characters, none of them stored past the first 300
    assert scrub(padding + TOKEN) == padding[:300]
    assert scrub(padding + "buyer@example.com") == padding[:300]
    assert scrub(padding[:-40] + TOKEN) == REDACTED  # inside the part that is examined
    assert scrub("x " * 990 + "buyer@example.com") == REDACTED


def test_scrub_checks_the_whole_value_before_cutting_it():
    assert scrub("x " * 200 + TOKEN) == REDACTED


# -- transactions -----------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_event_is_stored_when_the_transaction_commits():
    with transaction.atomic():
        audit("order_refund", order=3)
        assert not AuditEvent.objects.exists()  # not before the work it describes is real
    assert _events() == [("order_refund", {"order": "3"})]


@pytest.mark.django_db(transaction=True)
def test_event_from_rolled_back_work_is_dropped_but_still_logged(audit_log):
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            audit("order_refund", order=3)
            raise RuntimeError("boom")
    assert not AuditEvent.objects.exists()
    assert "event=order_refund order=3" in audit_log.text


@pytest.mark.django_db(transaction=True)
def test_rolled_back_savepoint_drops_only_its_own_events():
    with transaction.atomic():
        audit("outer", n=1)
        try:
            with transaction.atomic():
                audit("inner", n=2)
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        audit("after", n=3)
    assert [event for event, _ in _events()] == ["outer", "after"]


@pytest.mark.django_db(transaction=True)
def test_audit_in_a_broken_transaction_neither_raises_nor_queries():
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            try:
                RateCounter.objects.create(key=None, window=1, count=1, expires_at=timezone.now())
            except DatabaseError:
                pass
            # The transaction now refuses every query; audit() must not send one.
            audit("after_failure", step=1)
            RateCounter.objects.count()
    assert not AuditEvent.objects.exists()


@pytest.mark.django_db
def test_inside_the_test_transaction_nothing_is_written_until_commit(django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        audit("queued", n=1)
        assert not AuditEvent.objects.exists()
    assert len(callbacks) == 1
    assert _events() == [("queued", {"n": "1"})]


# -- failures ---------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_failed_write_never_raises_and_is_logged_once_by_type(audit_log):
    with mock.patch.object(AuditEvent.objects, "create", side_effect=DatabaseError(f"secret {TOKEN}")):
        audit("first", n=1)
        audit("second", n=2)
        with transaction.atomic():
            audit("third", n=3)
    failures = [r.getMessage() for r in audit_log.records if "audit_store_failed" in r.getMessage()]
    assert failures == ["event=audit_store_failed error=DatabaseError"]
    assert TOKEN not in audit_log.text
    # Once a write works again the next failure is reported again.
    audit("works", n=4)
    assert _events() == [("works", {"n": "4"})]
    with mock.patch.object(AuditEvent.objects, "create", side_effect=DatabaseError("again")):
        audit("fifth", n=5)
    assert sum("audit_store_failed" in r.getMessage() for r in audit_log.records) == 2


@pytest.mark.django_db(transaction=True)
def test_failed_write_inside_a_transaction_leaves_it_usable(audit_log):
    """A real constraint failure on the INSERT (a NULL event), from a commit
    hook run inside an open transaction: the savepoint takes the damage."""
    real_create = AuditEvent.objects.create

    def broken_create(**kwargs):
        return real_create(**{**kwargs, "event": None})

    with transaction.atomic():
        with mock.patch.object(AuditEvent.objects, "create", side_effect=broken_create):
            audit_module._store("bad", {})
        RateCounter.objects.create(key="still-works", window=1, count=1, expires_at=timezone.now())
    assert RateCounter.objects.filter(key="still-works").exists()
    assert not AuditEvent.objects.exists()
    assert "event=audit_store_failed error=IntegrityError" in audit_log.text


def test_audit_without_database_access_does_not_raise(audit_log):
    """No django_db mark: any query here raises. audit() still returns."""
    audit("no_db", n=1)
    assert "event=no_db n=1" in audit_log.text


def test_value_whose_str_raises_does_not_escape_the_store_step(audit_log):
    class Bad:
        calls = 0

        def __str__(self):
            Bad.calls += 1
            if Bad.calls > 1:  # the log line's own str() is the caller's business, as before
                raise ValueError("no")
            return "ok"

    audit("odd", value=Bad())
    assert "event=odd value=ok" in audit_log.text


# -- limits -----------------------------------------------------------------


@pytest.mark.parametrize("event, noisy", [
    ("login_rate_limited", True), ("register.rate_limited", True), ("claim_cooldown", True),
    ("mqtt_token_global_limit", True), ("lockout", True), ("otp_fail", True), ("login_fail", True),
    ("file_uploaded", False), ("printer_update", False), ("login_success", False),
    ("rate_limited_orders_exported", False),
])  # fmt: skip
def test_which_events_are_noisy(event, noisy):
    assert audit_module.is_noisy(event) is noisy


@pytest.fixture
def frozen_minute(monkeypatch):
    """Per-minute caps are keyed on the wall-clock minute: a burst that
    straddles a minute boundary gets two allowances. Pin the clock."""
    monkeypatch.setattr(audit_module.time, "time", lambda: 1_800_000_000.0)


@pytest.mark.django_db(transaction=True)
def test_burst_of_rate_limited_events_stores_twenty_a_minute(audit_log, frozen_minute):
    for i in range(1000):
        audit("login_rate_limited", ip=f"ip{i}")
    assert AuditEvent.objects.count() == 20
    assert [f["ip"] for f in AuditEvent.objects.order_by("pk").values_list("fields", flat=True)][:2] == ["ip0", "ip1"]
    lines = [r.getMessage() for r in audit_log.records]
    assert sum("event=login_rate_limited" in line for line in lines) == 1000  # the log line always
    assert [line for line in lines if "audit_store_capped" in line] == [
        "event=audit_store_capped name=login_rate_limited per_minute=20"
    ]


@pytest.mark.django_db(transaction=True)
def test_each_noisy_event_has_its_own_allowance_and_others_are_not_limited_by_it(frozen_minute):
    for i in range(30):
        audit("login_rate_limited", n=i)
        audit("otp_fail", n=i)
        audit("file_uploaded", order=i)
    counts = {name: AuditEvent.objects.filter(event=name).count() for name in
              ("login_rate_limited", "otp_fail", "file_uploaded")}  # fmt: skip
    assert counts == {"login_rate_limited": 20, "otp_fail": 20, "file_uploaded": 30}


@pytest.mark.django_db(transaction=True)
def test_allowance_starts_again_the_next_minute(monkeypatch):
    clock = [1_800_000_000.0]
    monkeypatch.setattr(audit_module.time, "time", lambda: clock[0])
    for i in range(25):
        audit("lockout", error="SignatureVerificationError")
    assert AuditEvent.objects.count() == 20
    clock[0] += 60
    for i in range(25):
        audit("lockout", error="SignatureVerificationError")
    assert AuditEvent.objects.count() == 40


@pytest.mark.django_db(transaction=True)
def test_ceiling_on_all_events_together(monkeypatch, audit_log, frozen_minute):
    monkeypatch.setattr(audit_module, "STORED_PER_MINUTE", 25)
    for i in range(30):
        audit("otp_fail", n=i)  # 20 stored; the 10 dropped use none of the ceiling
    for i in range(10):
        audit("file_uploaded", order=i)
    assert AuditEvent.objects.filter(event="file_uploaded").count() == 5
    assert AuditEvent.objects.count() == 25
    assert sum("event=audit_store_capped name=* per_minute=25" in r.getMessage() for r in audit_log.records) == 1
    assert audit_module.STORED_PER_MINUTE == 25 and audit_module.NOISY_PER_MINUTE == 20


def test_the_limits_are_the_agreed_ones():
    assert (audit_module.NOISY_PER_MINUTE, audit_module.STORED_PER_MINUTE) == (20, 2000)


@pytest.mark.django_db(transaction=True)
def test_rolled_back_event_uses_none_of_the_allowance():
    for i in range(30):
        with pytest.raises(RuntimeError):
            with transaction.atomic():
                audit("login_fail", n=i)
                raise RuntimeError("boom")
    for i in range(20):
        audit("login_fail", n=i)
    assert AuditEvent.objects.count() == 20


@pytest.mark.django_db(transaction=True)
def test_without_the_counters_noisy_events_are_dropped_and_the_rest_stored(monkeypatch, audit_log):
    def down(*args, **kwargs):
        raise RuntimeError(f"cache is down {TOKEN}")

    monkeypatch.setattr(audit_module.cache, "incr", down)
    monkeypatch.setattr(audit_module.cache, "add", down)
    audit("login_rate_limited", n=1)
    audit("file_uploaded", order=1)
    assert [event for event, _ in _events()] == ["file_uploaded"]
    assert "event=login_rate_limited n=1" in audit_log.text and TOKEN not in audit_log.text


def test_counting_when_another_worker_made_the_counter_first(monkeypatch):
    """incr finds nothing, add loses the race, incr then counts on the winner's."""
    real_incr = cache.incr
    calls = []

    def incr(key, *args, **kwargs):
        calls.append(key)
        if len(calls) == 1:
            cache.add(key, 7, 60)  # the other worker, in between
            raise ValueError("no such key")
        return real_incr(key, *args, **kwargs)

    monkeypatch.setattr(audit_module.cache, "incr", incr)
    assert audit_module._bump("audit:test") == 8
