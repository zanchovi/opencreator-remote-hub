"""Turn a Device's cached status (PROTOCOL.md section 3, untrusted JSON) into display values.

static/js/format.js renders the same strings for live updates; keep the two in step (labels, tones, number
formats), or a card changes wording the moment the first live message arrives.
Every value that came from the printer stays a plain string and is autoescaped by the templates."""

import json
import posixpath
import re

from django.utils import timezone

STATES = {
    # state: (label, badge tone). One word per printer: Printing / Paused / Idle / Error / Offline.
    "standby": ("Idle", "ok"),
    "printing": ("Printing", "info"),
    "paused": ("Paused", "warn"),
    "complete": ("Idle", "ok"),
    "cancelled": ("Idle", "ok"),
    "error": ("Error", "danger"),
    "offline_klippy": ("Printer software not running", "danger"),
}
NO_STATUS = ("No status yet", "muted")
OFFLINE = ("Offline", "muted")
JOB_CAPTIONS = {  # above the file name once the print is over, so an Idle printer doesn't look busy
    "complete": "Last print · finished",
    "cancelled": "Last print · cancelled",
    "error": "Last print · stopped by an error",
}
IDLE_STATES = {"standby", "complete", "cancelled"}  # print.start is allowed (PROTOCOL.md section 5)
ACTIVE_STATES = {"printing", "paused"}

_HEATER_ORDER = re.compile(r"^(extruder(\d*)|heater_bed|heater_generic .+|temperature_sensor .+)$")


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf") else None


def _str(v, limit=200):
    return v[:limit] if isinstance(v, str) else ""


def state_of(status: dict | None, online: bool) -> tuple[str, str]:
    if not online:
        return OFFLINE
    if not status:
        return NO_STATUS
    return STATES.get(status.get("state"), (_str(status.get("state"), 40) or "Unknown", "muted"))


def duration(seconds) -> str:
    """3725 -> '1 h 2 min', 300 -> '5 min', 20 -> 'under a minute'."""
    s = _num(seconds)
    if s is None or s < 0:
        return ""
    s = int(round(s))
    h, m = divmod(s // 60, 60)
    if h:
        return f"{h} h {m} min" if m else f"{h} h"
    if m:
        return f"{m} min"
    return "under a minute"


def temp(v) -> str:
    n = _num(v)
    return f"{round(n)}°" if n is not None else "–"


def temp_text(t: dict) -> str:
    """'210° / 215°' while heating to a target, '23° · off' for a heater that's off, '35°' for a sensor."""
    if not isinstance(t, dict):
        return "–"
    actual = temp(t.get("actual"))
    if "target" not in t:
        return actual
    target = _num(t.get("target"))
    return f"{actual} / {temp(target)}" if target else f"{actual} · off"


def heater_label(key: str) -> str:
    if key == "extruder":
        return "Nozzle"
    m = re.fullmatch(r"extruder(\d+)", key)
    if m:
        return f"Nozzle {int(m.group(1)) + 1}"
    if key == "heater_bed":
        return "Bed"
    name = key.split(" ", 1)[1] if " " in key else key
    return name.replace("_", " ").strip().capitalize() or key


def _heater_rank(key: str):
    if key.startswith("extruder"):
        return (0, key)
    if key == "heater_bed":
        return (1, key)
    if key.startswith("heater_generic "):
        return (2, key)
    return (3, key)


def heaters(status: dict | None) -> list[dict]:
    temps = status.get("temps") if isinstance(status, dict) else None
    if not isinstance(temps, dict):
        return []
    out = []
    for key in sorted((k for k in temps if isinstance(k, str) and _HEATER_ORDER.match(k)), key=_heater_rank):
        t = temps[key] if isinstance(temps[key], dict) else {}
        out.append({
            "key": key,
            "label": heater_label(key),
            "text": temp_text(t),
            "settable": "target" in t,
            "dom_id": "heater-" + re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-"),
            "args": json.dumps({"heater": key}),
            "off_args": json.dumps({"heater": key, "target": 0}),
        })
    return out


def ago(dt, now=None) -> str:
    """'just now', '5 min ago', '3 h ago', '2 days ago' (format.js ago() says the same)."""
    if dt is None:
        return ""
    secs = ((now or timezone.now()) - dt).total_seconds()
    if secs < 45:
        return "just now"
    if secs < 3600:
        return f"{max(1, round(secs / 60))} min ago"
    if secs < 86400:
        return f"{round(secs / 3600)} h ago"
    days = round(secs / 86400)
    return f"{days} day ago" if days == 1 else f"{days} days ago"


def conn_text(online: bool, last_seen_at) -> str:
    if online:
        return "Online"
    return f"Last seen {ago(last_seen_at)}" if last_seen_at else "Not connected yet"


def basename(path) -> str:
    return posixpath.basename(path) if isinstance(path, str) else ""


def summarize(device) -> dict:
    """Everything a printer card or the detail page shows, from Device.last_status and Device.online."""
    s = device.last_status if isinstance(device.last_status, dict) else None
    state = s.get("state") if s and isinstance(s.get("state"), str) else ""
    label, tone = state_of(s, device.online)
    job = s.get("job") if s and isinstance(s.get("job"), dict) else None
    progress = _num(job.get("progress")) if job else None
    pct = max(0, min(100, int(round(progress * 100)))) if progress is not None else 0
    layer = job.get("layer") if job and isinstance(job.get("layer"), dict) else None
    lc, lt = (_num(layer.get("current")), _num(layer.get("total"))) if layer else (None, None)
    q = s.get("queue") if s and isinstance(s.get("queue"), dict) else {}
    qjobs = [
        {"path": _str(j.get("filename"), 255), "name": basename(j.get("filename")),
         "args": json.dumps({"job_ids": [_str(j.get("job_id"), 64)]})}
        for j in (q.get("jobs") if isinstance(q.get("jobs"), list) else [])[:50]
        if isinstance(j, dict)
    ]
    temps = heaters(s)
    by_key = {h["key"]: h for h in temps}
    return {
        "id": device.id,
        "name": device.name,
        "online": bool(device.online),
        "last_seen_at": device.last_seen_at,
        "last_seen_ms": int(device.last_seen_at.timestamp() * 1000) if device.last_seen_at else "",
        "conn_text": conn_text(device.online, device.last_seen_at),
        "state": state,
        "state_label": label,
        "state_tone": tone,
        "has_status": s is not None,
        "has_job": bool(job) and state in ACTIVE_STATES | {"complete", "cancelled", "error"},
        "active": bool(device.online) and state in ACTIVE_STATES,
        "job_caption": JOB_CAPTIONS.get(state, "") if job else "",
        "filename": basename(job.get("filename")) if job else "",
        "path": _str(job.get("filename"), 255) if job else "",
        "progress": pct,
        "eta": duration(job.get("eta_s")) if job and state in ACTIVE_STATES else "",
        "elapsed": duration(job.get("print_duration_s")) if job else "",
        "layer": f"{int(lc)} / {int(lt)}" if lc is not None and lt else "",
        "message": _str(s.get("message")) if s else "",
        "heaters": temps,
        "nozzle": by_key.get("extruder", {}).get("text", "–"),
        "bed": by_key.get("heater_bed", {}).get("text", "–"),
        "queue_state": _str(q.get("state"), 20),
        "queue_jobs": qjobs,
    }
