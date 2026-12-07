"""A fake Moonraker for the E2E stack (python:3.8-slim, stdlib only).

Serves the endpoints ocremote/moonraker.py calls, keeps an in-memory printer (klippy state, print_stats, heaters,
files under the gcodes root, job queue) and records every request it receives. The test drives it through a
control API under /_control (only reachable from the host through the mapped test port):

  GET  /_control/log              -> {"requests": [...], "gcode": [...], "uploads": [...]}
  GET  /_control/state            -> the printer state, the file list and the job queue
  POST /_control/state  {...}     -> shallow-merge into the printer state (e.g. {"print_state": "printing"})
  GET  /_control/file?path=...    -> raw bytes of a stored file (404 if missing)
"""
import base64
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

LOCK = threading.Lock()
STATE = {
    "klippy_state": "ready",
    "print_state": "standby",
    "print_filename": "",
    "print_message": "",
    "print_duration": 0.0,
    "progress": 0.0,
    "temps": {"extruder": [201.5, 0.0], "heater_bed": [55.0, 0.0]},
    "sensors": {"temperature_sensor chamber": 31.0},
    "fan_speed": 0.25,
    "queue_state": "ready",
    "free_bytes": 10 * 1024 ** 3,
    "macros": {"gcode_macro SHELLY": {"gcode": "RUN_SHELL_COMMAND CMD=x"}},
}
FILES = {}        # relpath under gcodes -> {"data": bytes, "modified": float}
QUEUE = []        # [{"job_id", "filename", "time_added"}]
LOG = {"requests": [], "gcode": [], "uploads": []}


def _objects():
    names = ["webhooks", "print_stats", "virtual_sdcard", "display_status", "fan", "configfile"]
    names += list(STATE["temps"]) + list(STATE["sensors"])
    return names


def _query(objects):
    out = {}
    for name, fields in (objects or {}).items():
        if name == "webhooks":
            val = {"state": STATE["klippy_state"], "state_message": "Printer is ready"}
        elif name == "print_stats":
            val = {"state": STATE["print_state"], "filename": STATE["print_filename"],
                   "print_duration": STATE["print_duration"], "total_duration": STATE["print_duration"],
                   "message": STATE["print_message"], "info": {"current_layer": None, "total_layer": None}}
        elif name in ("virtual_sdcard", "display_status"):
            val = {"progress": STATE["progress"]}
        elif name == "fan":
            val = {"speed": STATE["fan_speed"]}
        elif name == "configfile":
            val = {"settings": STATE["macros"]}
        elif name in STATE["temps"]:
            actual, target = STATE["temps"][name]
            val = {"temperature": actual, "target": target}
        elif name in STATE["sensors"]:
            val = {"temperature": STATE["sensors"][name]}
        else:
            continue
        if isinstance(fields, list):
            val = {k: v for k, v in val.items() if k in fields}
        out[name] = val
    return out


def _parse_multipart(body, content_type):
    """-> {field: value str} and (filename, bytes) of the `file` part."""
    boundary = None
    for part in content_type.split(";"):
        part = part.strip()
        if part.startswith("boundary="):
            boundary = part[len("boundary="):].strip('"')
    if not boundary:
        raise ValueError("no boundary")
    fields, upload = {}, None
    delim = b"--" + boundary.encode()
    for chunk in body.split(delim)[1:]:
        if chunk.startswith(b"--"):
            break
        chunk = chunk[2:] if chunk.startswith(b"\r\n") else chunk
        head, _, data = chunk.partition(b"\r\n\r\n")
        if data.endswith(b"\r\n"):
            data = data[:-2]
        disp = {}
        for line in head.decode("utf-8", "replace").split("\r\n"):
            if line.lower().startswith("content-disposition:"):
                for item in line.split(";")[1:]:
                    k, _, v = item.strip().partition("=")
                    disp[k] = v.strip('"')
        if disp.get("name") == "file":
            upload = (disp.get("filename", ""), data)
        elif "name" in disp:
            fields[disp["name"]] = data.decode("utf-8", "replace")
    return fields, upload


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):   # keep the container log quiet
        pass

    # -- plumbing ----------------------------------------------------------------------------------
    def _send(self, status, obj=None, raw=None, ctype="application/json"):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ok(self, result):
        self._send(200, {"result": result})

    def _err(self, status, message):
        self._send(status, {"error": {"code": status, "message": message}})

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _handle(self, method):
        u = urlsplit(self.path)
        path, q = u.path, {k: v[0] for k, v in parse_qs(u.query).items()}
        body = self._body()
        if not path.startswith("/_control"):
            entry = {"method": method, "path": path, "query": q, "t": time.time()}
            if body and "multipart" not in (self.headers.get("Content-Type") or ""):
                try:
                    entry["json"] = json.loads(body.decode())
                except ValueError:
                    entry["raw_b64"] = base64.b64encode(body).decode()
            with LOCK:
                LOG["requests"].append(entry)
        try:
            with LOCK:
                self._route(method, path, q, body)
        except Exception as e:  # report harness bugs loudly
            self._err(500, "fake moonraker error: %r" % (e,))

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_DELETE(self):
        self._handle("DELETE")

    # -- routes ------------------------------------------------------------------------------------
    def _route(self, method, path, q, body):
        js = {}
        if body and "json" in (self.headers.get("Content-Type") or ""):
            js = json.loads(body.decode())

        # control API
        if path == "/_control/log" and method == "GET":
            return self._send(200, LOG)
        if path == "/_control/state" and method == "GET":
            return self._send(200, {"state": STATE, "queue": QUEUE,
                                    "files": {p: len(f["data"]) for p, f in FILES.items()}})
        if path == "/_control/state" and method == "POST":
            STATE.update(js)
            return self._send(200, {"state": STATE})
        if path == "/_control/file" and method == "GET":
            f = FILES.get(q.get("path", ""))
            if f is None:
                return self._err(404, "no such file")
            return self._send(200, raw=f["data"], ctype="application/octet-stream")

        # Moonraker
        if path == "/server/info" and method == "GET":
            return self._ok({"klippy_connected": True, "klippy_state": STATE["klippy_state"],
                             "moonraker_version": "fake-e2e"})
        if path == "/printer/objects/list" and method == "GET":
            return self._ok({"objects": _objects()})
        if path == "/printer/objects/query" and method == "POST":
            return self._ok({"eventtime": time.time(), "status": _query(js.get("objects"))})
        if path in ("/printer/print/pause", "/printer/print/resume", "/printer/print/cancel") and method == "POST":
            return self._ok("ok")
        if path == "/printer/print/start" and method == "POST":
            name = q.get("filename", "")
            if name not in FILES:
                return self._err(404, "file not found")
            STATE.update(print_state="printing", print_filename=name)
            return self._ok("ok")
        if path == "/printer/gcode/script" and method == "POST":
            LOG["gcode"].append(js.get("script", ""))
            return self._ok("ok")
        if path == "/printer/emergency_stop" and method == "POST":
            STATE["klippy_state"] = "ready"   # stays usable for later scenarios
            return self._ok("ok")
        if path == "/server/job_queue/status" and method == "GET":
            return self._ok({"queued_jobs": QUEUE, "queue_state": STATE["queue_state"]})
        if path == "/server/job_queue/job" and method == "POST":
            for name in js.get("filenames") or []:
                if name not in FILES:
                    return self._err(400, "file %s does not exist" % name)
            for name in js.get("filenames") or []:
                QUEUE.append({"job_id": uuid.uuid4().hex[:10].upper(), "filename": name, "time_added": time.time()})
            return self._ok({"queued_jobs": QUEUE, "queue_state": STATE["queue_state"]})
        if path == "/server/job_queue/job" and method == "DELETE":
            ids = set((q.get("job_ids") or "").split(","))
            QUEUE[:] = [j for j in QUEUE if j["job_id"] not in ids]
            return self._ok({"queued_jobs": QUEUE, "queue_state": STATE["queue_state"]})
        if path in ("/server/job_queue/start", "/server/job_queue/pause") and method == "POST":
            STATE["queue_state"] = "ready" if path.endswith("start") else "paused"
            return self._ok({"queued_jobs": QUEUE, "queue_state": STATE["queue_state"]})
        if path == "/server/files/list" and method == "GET":
            return self._ok([{"path": p, "size": len(f["data"]), "modified": f["modified"], "permissions": "rw"}
                             for p, f in FILES.items()])
        if path == "/server/files/metadata" and method == "GET":
            name = q.get("filename", "")
            if name not in FILES:
                return self._err(404, "Metadata not available for <%s>" % name)
            return self._ok({"filename": name, "size": len(FILES[name]["data"]), "modified": FILES[name]["modified"]})
        if path == "/server/files/directory" and method == "GET":
            return self._ok({"dirs": [], "files": [], "disk_usage": {"total": 2 * STATE["free_bytes"],
                                                                    "used": STATE["free_bytes"],
                                                                    "free": STATE["free_bytes"]}})
        if path.startswith("/server/files/gcodes/") and method == "DELETE":
            name = unquote(path[len("/server/files/gcodes/"):])
            if FILES.pop(name, None) is None:
                return self._err(404, "file not found")
            return self._ok({"item": {"path": name, "root": "gcodes"}, "action": "delete_file"})
        if path == "/server/files/upload" and method == "POST":
            fields, upload = _parse_multipart(body, self.headers.get("Content-Type") or "")
            if upload is None:
                return self._err(400, "no file part")
            if fields.get("root", "gcodes") != "gcodes":
                return self._err(400, "bad root")
            rel = "/".join(x for x in (fields.get("path", "").strip("/"), upload[0]) if x)
            FILES[rel] = {"data": upload[1], "modified": time.time()}
            LOG["uploads"].append({"path": rel, "root": fields.get("root"), "size": len(upload[1]),
                                   "fields": fields})
            # Moonraker answers uploads without the "result" wrapper.
            return self._send(201, {"item": {"path": rel, "root": "gcodes", "size": len(upload[1])},
                                    "print_started": False, "print_queued": False, "action": "create_file"})
        return self._err(404, "not found: %s %s" % (method, path))


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 7125), Handler).serve_forever()
