"""Broker health for the overview: a single EMQX stats call that never raises."""

import logging

import requests
from django.conf import settings

log = logging.getLogger(__name__)


def broker_health() -> dict:
    """{"ok": True, "connections": int|None} or {"ok": False}. Never raises, never echoes the error."""
    try:
        auth = (settings.EMQX_API_KEY, settings.EMQX_API_SECRET) if settings.EMQX_API_KEY else None
        resp = requests.get(f"{settings.EMQX_API_URL}/api/v5/stats", auth=auth, timeout=3)
        resp.raise_for_status()
        data = resp.json()
        nodes = data if isinstance(data, list) else [data]
        counts = [n.get("connections.count") for n in nodes if isinstance(n, dict)]
        counts = [c for c in counts if isinstance(c, int)]
        return {"ok": True, "connections": sum(counts) if counts else None}
    except Exception as exc:  # noqa: BLE001 - health is informational
        log.warning("event=broker_health_failed error=%s", type(exc).__name__)
        return {"ok": False}
