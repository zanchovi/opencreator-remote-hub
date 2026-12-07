"""Message handling for the hub's MQTT worker (PROTOCOL.md sections 2-5, 6.2). No broker needed: the worker
feeds `handle()` from a single thread and calls `tick()` regularly. A message is attributed to a device by its
topic only; every string a device publishes is untrusted text."""
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.db import close_old_connections
from django.db.models import Q

from apps.jobs.models import Job
from apps.printers.models import Device

log = logging.getLogger(__name__)

MAX_PAYLOAD = 64 * 1024
DETAIL_MAX = 500
STATUS_MIN_INTERVAL_S = 30.0
OFFLINE_AFTER_S = 300.0
NOTIFY_MIN_INTERVAL_S = 600.0
# The API writes the Job before publishing, so a reply normally finds it at once. Unmatched replies that could still
# be for a job (a 32-hex req_id, and not a browser command's answer) are retried twice, in case of a slow commit.
RETRY_DELAYS_S = (0.5, 2.0)
MAX_PENDING_RETRIES = 256
# Per-device token bucket in front of all DB work: one chatty device cannot starve the worker for everyone.
DEVICE_RATE_PER_S = 10.0
DEVICE_BURST = 30.0
DROP_LOG_INTERVAL_S = 60.0
TOUCH_MIN_INTERVAL_S = 30.0
PRUNE_EVERY_S = 60.0
# Jobs the printer stopped answering for are failed: sent/accepted ones this long after they were created,
# downloading ones this long after the last progress event (progress refreshes updated_at at most every minute).
STALE_EVERY_S = 60.0
PRE_DOWNLOAD_TIMEOUT_S = 180.0
# The agent sends no progress while it scans the file and uploads it to Moonraker; a 512 MB file on the printer can
# take well over 10 min, so allow 30.
DOWNLOAD_SILENCE_S = 1800.0
PROGRESS_TOUCH_S = 60.0
TIMEOUT_DETAIL = "timeout: The printer stopped answering."

_ULID = r"[0-9a-hjkmnp-tv-z]{26}"
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_CMD_ID = re.compile(r"[0-9a-f]{32}")   # Job.cmd_id: uuid4 hex

PRE_DOWNLOAD = ("sent", "accepted")
FINISHED_FROM = ("sent", "accepted", "downloading")
ACTION_STATUS = {"store": "stored", "queue": "queued", "print": "printing"}
RESULT_FLAG = {"complete": "notify_print_finished", "cancelled": "notify_print_failed", "error": "notify_print_failed"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _plain(value, limit: int) -> str:
    """Untrusted device text -> single-line plain text, at most `limit` chars."""
    return _CTRL.sub(" ", value if isinstance(value, str) else str(value))[:limit]


def _may_answer_job(data: dict) -> bool:
    """Whether a resp could answer a job.download: a failure, or a success whose result is {"accepted": true}.
    Browser commands (pause, files.list, ...) answer success with other results; those never match a Job."""
    if data.get("ok") is not True:
        return True
    result = data.get("result")
    return isinstance(result, dict) and result.get("accepted") is True


def _error_detail(err) -> str:
    if not isinstance(err, dict):
        return "unknown: no error details"
    code = _plain(err.get("code", "unknown"), 64)
    message = _plain(err.get("message", ""), DETAIL_MAX)
    return f"{code}: {message}"[:DETAIL_MAX]


class Handler:
    def __init__(self, prefix: str | None = None, clock=time.monotonic):
        self.prefix = (prefix or settings.TOPIC_PREFIX).rstrip("/")
        self.clock = clock
        self._topic_re = re.compile(rf"{re.escape(self.prefix)}/d/({_ULID})/(status|conn|event|resp)")
        self._status_written: dict[str, tuple[float, object]] = {}   # device -> (time, state)
        self._offline_since: dict[str, float] = {}
        self._offline_notified: set[str] = set()
        self._last_email: dict[tuple[str, str], float] = {}
        self._retries: list[tuple[float, int, str, bytes]] = []       # (due, attempt, topic, payload)
        self._buckets: dict[str, tuple[float, float]] = {}            # device -> (tokens, time)
        self._drops: dict[str, tuple[float, int]] = {}                # device -> (last log time, dropped since)
        self._seen_written: dict[str, float] = {}                     # device -> time of last last_seen write
        self._next_prune = clock() + PRUNE_EVERY_S
        self._next_stale = clock()                                    # first tick checks at once

    # --- entry points --------------------------------------------------------------------------------

    def handle(self, topic: str, payload: bytes, retained: bool = False) -> None:
        """Never raises. Malformed input, and messages over the device's rate, are dropped."""
        try:
            m = self._topic_re.fullmatch(topic) if isinstance(topic, str) else None
            if m is not None and not self._admit(m.group(1), self.clock()):
                return
            self._handle(topic, payload, retained, attempt=0)
        except Exception:
            log.exception("mqtt: failed to handle a message on %s", str(topic)[:200])
            self._recover_db()

    def tick(self, now: float | None = None) -> None:
        """Run due retries, fail stale jobs (about once a minute) and send offline notifications. Cheap; may be
        called often."""
        now = self.clock() if now is None else now
        try:
            if now >= self._next_prune:
                self._next_prune = now + PRUNE_EVERY_S
                self._prune(now)
            if now >= self._next_stale:
                self._next_stale = now + STALE_EVERY_S
                self._fail_stale_jobs()
            due = [r for r in self._retries if r[0] <= now]
            if due:
                self._retries = [r for r in self._retries if r[0] > now]
                for _, attempt, topic, payload in due:
                    self._handle(topic, payload, False, attempt=attempt)
            for dev_id, since in list(self._offline_since.items()):
                if dev_id not in self._offline_notified and now - since > OFFLINE_AFTER_S:
                    self._offline_notified.add(dev_id)
                    self._notify_offline(dev_id, now)
        except Exception:
            log.exception("mqtt: tick failed")
            self._recover_db()

    # --- per-device rate ------------------------------------------------------------------------------

    def _admit(self, device_id: str, now: float) -> bool:
        """Take a token from the device's bucket (DEVICE_RATE_PER_S, burst DEVICE_BURST). No DB access."""
        tokens, last = self._buckets.get(device_id, (DEVICE_BURST, now))
        tokens = min(DEVICE_BURST, tokens + max(0.0, now - last) * DEVICE_RATE_PER_S)
        if tokens >= 1.0:
            self._buckets[device_id] = (tokens - 1.0, now)
            return True
        self._buckets[device_id] = (tokens, now)
        logged, count = self._drops.get(device_id, (None, 0))
        count += 1
        if logged is None or now - logged >= DROP_LOG_INTERVAL_S:
            log.warning("mqtt: device %s is over its message rate; dropped %d message(s)", device_id, count)
            logged, count = now, 0
        self._drops[device_id] = (logged, count)
        return False

    def _prune(self, now: float) -> None:
        """Forget per-device state that no longer changes anything (a full bucket, an old write or log)."""
        refill_s = DEVICE_BURST / DEVICE_RATE_PER_S
        self._buckets = {d: v for d, v in self._buckets.items() if now - v[1] < refill_s}
        self._drops = {d: v for d, v in self._drops.items() if now - v[0] < DROP_LOG_INTERVAL_S}
        self._seen_written = {d: t for d, t in self._seen_written.items() if now - t < TOUCH_MIN_INTERVAL_S}

    @staticmethod
    def _recover_db() -> None:
        try:
            close_old_connections()
        except Exception:
            pass

    # --- parsing -------------------------------------------------------------------------------------

    def _parse(self, topic, payload):
        m = self._topic_re.fullmatch(topic) if isinstance(topic, str) else None
        if m is None:
            log.debug("mqtt: dropping message on unexpected topic")
            return None
        if not isinstance(payload, (bytes, bytearray)) or len(payload) > MAX_PAYLOAD:
            log.warning("mqtt: dropping oversize payload from device %s", m.group(1))
            return None
        try:
            msg = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            log.warning("mqtt: dropping invalid JSON from device %s", m.group(1))
            return None
        return m.group(1), m.group(2), msg

    def _handle(self, topic, payload, retained: bool, attempt: int) -> None:
        parsed = self._parse(topic, payload)
        if parsed is None:
            return
        device_id, leaf, msg = parsed
        if leaf == "conn":
            self._on_conn(device_id, msg, retained, self.clock())
            return
        if retained or not isinstance(msg, dict) or msg.get("v") != 1 or not isinstance(msg.get("data"), dict):
            return
        type_, data = msg.get("type"), msg["data"]
        if leaf == "status":
            if type_ == "status":
                self._on_status(device_id, data, self.clock())
            return
        if leaf == "event":
            self._touch(device_id)
            if type_ == "print.finished":
                self._on_print_finished(device_id, data, self.clock())
                return
        req_id = data.get("req_id")
        if not isinstance(req_id, str) or not _CMD_ID.fullmatch(req_id):
            return              # not a Job's cmd_id (a browser command's, or garbage): nothing to look up
        if leaf == "resp" and type_ == "resp":
            matched = self._on_resp(device_id, req_id, data)
        elif leaf == "event" and type_ == "download.progress":
            matched = self._on_progress(device_id, req_id)
        elif leaf == "event" and type_ == "download.finished":
            matched = self._on_download_finished(device_id, req_id, data)
        else:
            return
        if matched or (leaf == "resp" and not _may_answer_job(data)):
            return
        if attempt < len(RETRY_DELAYS_S) and len(self._retries) < MAX_PENDING_RETRIES:
            self._retries.append((self.clock() + RETRY_DELAYS_S[attempt], attempt + 1, topic, bytes(payload)))

    # --- conn / status -------------------------------------------------------------------------------

    def _touch(self, device_id: str) -> None:
        """last_seen_at, written at most once per TOUCH_MIN_INTERVAL_S per device."""
        now = self.clock()
        last = self._seen_written.get(device_id)
        if last is not None and now - last < TOUCH_MIN_INTERVAL_S:
            return
        Device.objects.filter(id=device_id).update(last_seen_at=_now())
        self._seen_written[device_id] = now

    def _on_conn(self, device_id: str, msg, retained: bool, now: float) -> None:
        if not isinstance(msg, dict):
            return
        # The MQTT will is a full envelope too (type "conn", data {"online": false}); the bare form is tolerated.
        data = msg["data"] if isinstance(msg.get("data"), dict) else msg
        online = data.get("online")
        if not isinstance(online, bool):
            if not retained:
                self._touch(device_id)
            return
        if retained:
            # A replay: it may reconcile the flag after a worker restart, but is not "seen now" and
            # must not start offline timers.
            Device.objects.filter(id=device_id).update(online=online)
            return
        was_online = Device.objects.filter(id=device_id).values_list("online", flat=True).first()
        if was_online is None:
            return                                  # unknown device
        Device.objects.filter(id=device_id).update(online=online, last_seen_at=_now())
        self._seen_written[device_id] = now
        if online:
            self._offline_since.pop(device_id, None)
            self._offline_notified.discard(device_id)
        elif was_online or device_id not in self._offline_since:
            self._offline_since.setdefault(device_id, now)

    def _on_status(self, device_id: str, data: dict, now: float) -> None:
        state = data.get("state")
        last = self._status_written.get(device_id)
        if last is not None and now - last[0] < STATUS_MIN_INTERVAL_S and last[1] == state:
            return
        if len(json.dumps(data, separators=(",", ":"))) > MAX_PAYLOAD:
            return
        stamp = _now()
        Device.objects.filter(id=device_id).update(last_status=data, last_status_at=stamp, last_seen_at=stamp)
        self._status_written[device_id] = (now, state)
        self._seen_written[device_id] = now

    # --- jobs ----------------------------------------------------------------------------------------

    def _transition(self, device_id: str, req_id: str, from_: tuple, status: str, detail: str | None = None) -> bool:
        """Atomic conditional update. True when the job exists for this device (moved or not), so duplicate or
        out-of-order messages are not retried."""
        values: dict = {"status": status, "updated_at": _now()}
        if detail is not None:
            values["detail"] = detail
        qs = Job.objects.filter(cmd_id=req_id, device_id=device_id)
        if qs.filter(status__in=from_).update(**values):
            return True
        return qs.exists()

    def _on_progress(self, device_id: str, req_id: str) -> bool:
        """sent/accepted -> downloading. While downloading, refresh updated_at at most every PROGRESS_TOUCH_S so a
        long download is not taken for a silent one. One conditional UPDATE; True when the job exists."""
        now = _now()
        moves = Q(status__in=PRE_DOWNLOAD) | Q(status="downloading",
                                                 updated_at__lt=now - timedelta(seconds=PROGRESS_TOUCH_S))
        qs = Job.objects.filter(cmd_id=req_id, device_id=device_id)
        if qs.filter(moves).update(status="downloading", updated_at=now):
            return True
        return qs.exists()

    def _fail_stale_jobs(self) -> int:
        """Fail jobs the printer stopped answering for. Conditional UPDATEs: a job that moved on meanwhile is left
        alone, and a late reply for a failed job changes nothing (failed is terminal)."""
        now = _now()
        values = {"status": "failed", "detail": TIMEOUT_DETAIL, "updated_at": now}
        n = Job.objects.filter(status__in=PRE_DOWNLOAD,
                               created_at__lt=now - timedelta(seconds=PRE_DOWNLOAD_TIMEOUT_S)).update(**values)
        n += Job.objects.filter(status="downloading",
                                updated_at__lt=now - timedelta(seconds=DOWNLOAD_SILENCE_S)).update(**values)
        if n:
            log.info("mqtt: %d job(s) timed out waiting for the printer", n)
        return n

    def _on_resp(self, device_id: str, req_id: str, data: dict) -> bool:
        if data.get("ok") is True:
            return self._transition(device_id, req_id, ("sent",), "accepted")
        return self._transition(device_id, req_id, ("sent",), "rejected", _error_detail(data.get("error")))

    def _on_download_finished(self, device_id: str, req_id: str, data: dict) -> bool:
        if data.get("ok") is not True:
            return self._transition(device_id, req_id, FINISHED_FROM, "failed", _error_detail(data.get("error")))
        action = (Job.objects.filter(cmd_id=req_id, device_id=device_id).values_list("action", flat=True).first())
        if action is None:
            return False
        status = "queued" if data.get("queued_instead") is True else ACTION_STATUS.get(action, "stored")
        return self._transition(device_id, req_id, FINISHED_FROM, status)

    # --- notifications -------------------------------------------------------------------------------

    def _on_print_finished(self, device_id: str, data: dict, now: float) -> None:
        result = data.get("result")
        flag = RESULT_FLAG.get(result) if isinstance(result, str) else None
        if flag is None:
            return
        kind = "finished" if result == "complete" else "failed"
        self._notify(device_id, kind, flag, "email/notify_print_" + kind, now,
                     {"filename": _plain(data.get("filename", ""), 120), "result": result})

    def _notify_offline(self, device_id: str, now: float) -> None:
        self._notify(device_id, "offline", "notify_printer_offline", "email/notify_printer_offline", now, {})

    def _notify(self, device_id: str, kind: str, flag: str, template: str, now: float, extra: dict) -> None:
        if not settings.EMAIL_ENABLED:
            return
        key = (device_id, kind)
        prev = self._last_email.get(key)
        if prev is not None and now - prev < NOTIFY_MIN_INTERVAL_S:
            return
        device = Device.objects.filter(id=device_id).values("name", "workspace_id").first()
        if device is None:
            return
        from django.contrib.auth import get_user_model
        emails = list(get_user_model().objects
                      .filter(memberships__workspace_id=device["workspace_id"], is_active=True, **{flag: True})
                      .exclude(email="").values_list("email", flat=True).distinct())
        self._last_email[key] = now
        if not emails:
            return
        from apps.core.email import send_templated
        site = settings.SITE_URL.rstrip("/")
        context = {"printer_name": _plain(device["name"], 64), "printer_url": f"{site}/printers/{device_id}/",
                   "settings_url": f"{site}/accounts/settings/", **extra}
        for email in emails:
            try:
                send_templated([email], template, context, on_commit=False)
            except Exception:
                log.exception("mqtt: sending %s notification failed", kind)
