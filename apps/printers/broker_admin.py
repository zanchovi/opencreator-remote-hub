"""EMQX admin API: bans + kicks for revocation (PROTOCOL.md 1.5). Sync port of the FastAPI hub's BrokerAdmin
(ban body and `until` format verified against EMQX 5.8.9).

Nothing here raises. A ban that fails is logged at ERROR and appended to a pending list in Django's cache
(shared across processes with the database cache); the MQTT worker calls retry_pending() every 10 s until each
ban succeeds or its window has passed. A retried ban that succeeds is followed by a kick, since the kick that
went with it most likely failed too."""
import logging
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests
from django.conf import settings
from django.core.cache import cache

log = logging.getLogger(__name__)

TIMEOUT_S = 10
PENDING_KEY = "broker:pending_bans"
LOCK_KEY = "broker:pending_bans:lock"
LOCK_TTL_S = 10
LOCK_WAIT_S = 2.0
PENDING_MAX = 5000


def _rfc3339(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _PendingLock:
    """Best-effort cross-process lock (cache.add) around read-modify-write of the pending list. If it can't be
    taken within LOCK_WAIT_S the update goes ahead anyway: losing an entry to a race is better than losing it
    to a stuck lock."""

    def __enter__(self):
        self.token = secrets.token_hex(8)
        deadline = time.monotonic() + LOCK_WAIT_S
        self.held = False
        while True:
            try:
                if cache.add(LOCK_KEY, self.token, LOCK_TTL_S):
                    self.held = True
                    return self
            except Exception as e:  # noqa: BLE001 - cache down: proceed unlocked
                log.error("broker pending-ban lock unavailable: %s", type(e).__name__)
                return self
            if time.monotonic() >= deadline:
                log.warning("broker pending-ban lock busy; proceeding unlocked")
                return self
            time.sleep(0.05)

    def __exit__(self, *exc):
        if self.held:
            try:
                if cache.get(LOCK_KEY) == self.token:
                    cache.delete(LOCK_KEY)
            except Exception:  # noqa: BLE001
                pass
        return False


def _save_pending(entries: list[dict]) -> None:
    if not entries:
        cache.delete(PENDING_KEY)
        return
    timeout = max(e["until_ts"] for e in entries) - int(time.time()) + 60
    cache.set(PENDING_KEY, entries, max(timeout, 60))


def pending_bans() -> list[dict]:
    try:
        return list(cache.get(PENDING_KEY) or [])
    except Exception as e:  # noqa: BLE001
        log.error("broker pending-ban list unavailable: %s", type(e).__name__)
        return []


class BrokerAdmin:
    """EMQX REST API v5 with HTTP Basic auth (api key : secret). Make one per revocation: after a connection
    error or timeout the instance stops calling the broker (bans go straight to the pending list, kicks are
    skipped), so revoking many users while EMQX is down doesn't take TIMEOUT_S per call."""

    def __init__(self, api_url: str | None = None, api_key: str | None = None, api_secret: str | None = None,
                 session: requests.Session | None = None):
        self.api_url = (api_url if api_url is not None else settings.EMQX_API_URL).rstrip("/")
        key = api_key if api_key is not None else settings.EMQX_API_KEY
        secret = api_secret if api_secret is not None else settings.EMQX_API_SECRET
        self.http = session or requests.Session()
        self.http.auth = (key, secret)
        self.down = False

    def _request(self, method: str, path: str, **kw):
        """The response, or None after a transport failure (which marks the broker down for this instance)."""
        if self.down:
            return None
        try:
            return self.http.request(method, self.api_url + path, timeout=TIMEOUT_S, **kw)
        except requests.RequestException as e:
            self.down = True
            log.error("EMQX API %s %s failed: %s", method, path.split("?")[0], type(e).__name__)
            return None

    # --- bans ------------------------------------------------------------------------------------

    def _post_ban(self, body: dict) -> bool:
        """True on success (including 'already exists'); False on any failure. Never raises."""
        r = self._request("POST", "/api/v5/banned", json=body)
        if r is None:
            log.error("EMQX ban %s %s failed: broker unreachable", body["as"], body["who"])
            return False
        if r.status_code in (200, 201):
            return True
        if r.status_code == 409 or "ALREADY_EXISTS" in r.text[:1000]:
            return True
        log.error("EMQX ban %s %s failed: HTTP %s", body["as"], body["who"], r.status_code)
        return False

    def ban(self, as_: str, who: str, seconds: int, reason: str) -> bool:
        """POST /api/v5/banned {"as": "clientid"|"username", "who", "until": "YYYY-MM-DDTHH:MM:SSZ", "reason"}.
        Returns whether it took effect now; failures are queued for retry_pending(). Never raises."""
        until_ts = int(time.time()) + int(seconds)
        body = {"as": as_, "who": who, "until": _rfc3339(until_ts), "reason": reason}
        try:
            if self._post_ban(body):
                return True
        except Exception:  # noqa: BLE001 - never raise into a revocation
            log.exception("EMQX ban %s %s failed unexpectedly", as_, who)
        self._queue(body, until_ts)
        return False

    def _queue(self, body: dict, until_ts: int) -> None:
        entry = {"id": secrets.token_hex(8), **body, "until_ts": until_ts}
        try:
            with _PendingLock():
                entries = pending_bans()
                entries.append(entry)
                if len(entries) > PENDING_MAX:
                    dropped = len(entries) - PENDING_MAX
                    entries = entries[dropped:]
                    log.error("EMQX pending-ban list full: dropped %s oldest entries", dropped)
                _save_pending(entries)
        except Exception as e:  # noqa: BLE001
            log.error("EMQX ban %s %s could not be queued for retry: %s", body["as"], body["who"], type(e).__name__)

    def retry_pending(self) -> int:
        """Retry queued bans whose window hasn't passed; drop the rest. A ban that succeeds is followed by a kick.
        Returns how many are still pending. Never raises."""
        try:
            entries = pending_bans()
            if not entries:
                return 0
            now = int(time.time())
            done: set[str] = set()
            for e in entries:
                if e["until_ts"] <= now:
                    log.error("EMQX ban %s %s abandoned: window passed", e["as"], e["who"])
                    done.add(e["id"])
                    continue
                body = {k: e[k] for k in ("as", "who", "until", "reason")}
                if self._post_ban(body):
                    done.add(e["id"])
                    if e["as"] == "clientid":
                        self.kick(e["who"])
                    else:
                        self.kick_username(e["who"])
            with _PendingLock():
                # Re-read: entries may have been queued while we were calling the broker.
                remaining = [e for e in pending_bans() if e["id"] not in done]
                _save_pending(remaining)
            return len(remaining)
        except Exception:  # noqa: BLE001
            log.exception("EMQX pending-ban retry failed")
            return -1

    # --- kicks -----------------------------------------------------------------------------------

    def kick(self, clientid: str) -> None:
        """DELETE /api/v5/clients/{clientid}; 404 is success. Never raises."""
        try:
            r = self._request("DELETE", f"/api/v5/clients/{quote(clientid, safe='')}")
            if r is not None and r.status_code not in (200, 204, 404):
                log.error("EMQX kick %s failed: HTTP %s", clientid, r.status_code)
        except Exception:  # noqa: BLE001
            log.exception("EMQX kick %s failed unexpectedly", clientid)

    def kick_username(self, username: str) -> None:
        """Kick every client with that username (GET /api/v5/clients?username=..., then kick each). Never raises."""
        try:
            r = self._request("GET", "/api/v5/clients", params={"username": username, "limit": 100})
            if r is None:
                return
            if r.status_code != 200:
                log.error("EMQX client lookup for %s failed: HTTP %s", username, r.status_code)
                return
            ids = [c["clientid"] for c in r.json().get("data", []) if isinstance(c, dict) and "clientid" in c]
        except Exception as e:  # noqa: BLE001
            log.error("EMQX client lookup for %s failed: %s", username, type(e).__name__)
            return
        for cid in ids:
            self.kick(cid)


def get_broker_admin() -> BrokerAdmin:
    """A fresh BrokerAdmin from settings (tests monkeypatch this)."""
    return BrokerAdmin()


def retry_pending() -> int:
    """Entry point for the MQTT worker (every 10 s)."""
    return get_broker_admin().retry_pending()
