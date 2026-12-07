"""End-to-end: the real Django hub (web, admin, MQTT worker, postgres) + the real EMQX (production emqx.conf) + the
real printer agent against a fake Moonraker (tests/e2e/run.sh). Users act through the server-rendered pages with a
requests.Session per person, like a browser: GET the form, take csrfmiddlewaretoken from the HTML, POST it back with
a Referer. Their MQTT side is a paho ws client with the exact username/clientid/token from /api/v1/mqtt/token.

The scenarios run in file order and share state through S (filled by earlier scenarios); one whose prerequisite
failed is skipped rather than failing for the same reason twice. Waits poll a condition against a deadline; the
timeouts are upper bounds, not sleeps."""
import base64
import hashlib
import html
import json
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import jwt
import paho.mqtt.client as mqtt
import pytest
import requests
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

pytestmark = pytest.mark.e2e

HERE = Path(__file__).parent
COMPOSE = ["docker", "compose", "-f", str(HERE / "docker-compose.e2e.yml")]
WEB = "http://127.0.0.1:28000"           # web (ROLE=public), as the driver reaches it
ADMIN = "http://127.0.0.1:28001"         # admin (ROLE=admin)
SITE_URL = "http://web:8000"             # what the hub puts in URLs; the agent's hub_url
WS_HOST, WS_PORT = "127.0.0.1", 28083
EMQX_API = "http://127.0.0.1:28084/api/v5"
EMQX_AUTH = ("ocr-e2e", "ocr-e2e-secret")
MR = "http://127.0.0.1:27125"
P = "ocr/v1"
PRINTER_NAME = "e2e-printer"             # the agent container's hostname
CODE_RE = r"[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{4}-[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{4}"

OWNER = ("owner@e2e.test", "E2E Owner", "plinth-otter-e2e-owner-71")
VIEWER = ("viewer@e2e.test", "E2E Viewer", "plinth-otter-e2e-viewer-72")
OUTSIDER = ("outsider@e2e.test", "E2E Outsider", "plinth-otter-e2e-outsider-73")

# Fake Moonraker's initial printer state (fake_moonraker.STATE).
EXPECTED_TEMPS = {"extruder": {"actual": 201.5, "target": 0.0}, "heater_bed": {"actual": 55.0, "target": 0.0},
                  "temperature_sensor chamber": {"actual": 31.0}}

S: dict = {}          # shared scenario state
CLIENTS: list = []    # MQTT clients to close at module teardown
TIMINGS: dict = {}    # printed at the end (-s) and in the per-test output


# --- generic helpers ----------------------------------------------------------------------------------


def need(*keys):
    missing = [k for k in keys if k not in S]
    if missing:
        pytest.skip(f"prerequisite scenario did not complete (missing {', '.join(missing)})")
    return [S[k] for k in keys] if len(keys) > 1 else S[keys[0]]


def wait_until(pred, timeout, desc, interval=0.25):
    """Poll pred() until it returns something truthy; return it. AssertionError with desc on timeout."""
    deadline = time.monotonic() + timeout
    while True:
        last = pred()
        if last:
            return last
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout:.0f} s waiting for {desc} (last: {last!r})")
        time.sleep(interval)


def timing(name, t0):
    TIMINGS[name] = round(time.monotonic() - t0, 1)
    print(f"TIMING {name}: {TIMINGS[name]} s")


def compose(*args, check=True, timeout=120):
    r = subprocess.run([*COMPOSE, *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise AssertionError(f"docker compose {' '.join(args)} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return r


def logs(service) -> str:
    r = compose("logs", "--no-color", service, check=False)
    return r.stdout + r.stderr


def agent_exec(*cmd, check=True, stdin=None):
    r = subprocess.run([*COMPOSE, "exec", "-T", "agent", *cmd], capture_output=True, text=True, timeout=60,
                       input=stdin)
    if check and r.returncode != 0:
        raise AssertionError(f"agent exec {cmd} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return r


def agent_json(path):
    """A JSON file inside the agent container, or None if it doesn't exist."""
    r = agent_exec("cat", path, check=False)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


def emqx_get(path, **params):
    return requests.get(EMQX_API + path, params=params, auth=EMQX_AUTH, timeout=10)


def emqx_client(clientid):
    """The EMQX client record, or None when not connected."""
    r = emqx_get(f"/clients/{clientid}")
    if r.status_code == 404:
        return None
    r.raise_for_status()
    body = r.json()
    return body if body.get("connected", True) else None


def emqx_clients_by_username(username):
    r = emqx_get("/clients", username=username, limit=100)
    r.raise_for_status()
    return [c for c in r.json().get("data", []) if c.get("connected", True)]


def emqx_subscriptions(clientid) -> list:
    r = emqx_get("/subscriptions", clientid=clientid, limit=100)
    r.raise_for_status()
    return [s["topic"] for s in r.json().get("data", [])]


def emqx_banned():
    r = emqx_get("/banned", limit=1000)
    r.raise_for_status()
    return {(b["as"], b["who"]) for b in r.json().get("data", [])}


def fake_log():
    return requests.get(MR + "/_control/log", timeout=10).json()


def fake_state():
    return requests.get(MR + "/_control/state", timeout=10).json()


def fake_requests(method, path):
    return [r for r in fake_log()["requests"] if r["method"] == method and r["path"] == path]


def pair_codes_shown():
    """Every code the agent put on the printer screen (M117 Pair: XXXX-XXXX), oldest first."""
    return [m for script in fake_log()["gcode"] for m in re.findall(r"^M117 Pair: (" + CODE_RE + ")$", script, re.M)]


def jwt_claims(token):
    return jwt.decode(token, options={"verify_signature": False})


def t(device_id, leaf):
    return f"{P}/d/{device_id}/{leaf}"


def local_url(url):
    """A URL the hub built from SITE_URL (http://web:8000/...) -> the same path on the driver's address."""
    assert url.startswith(SITE_URL + "/"), url
    return WEB + url[len(SITE_URL):]


# --- the browser --------------------------------------------------------------------------------------

_CSRF_RE = re.compile(r'name="csrfmiddlewaretoken" value="([^"]+)"')


class Browser:
    """One person's browser: a cookie jar and form posts with the CSRF token taken from the page."""

    def __init__(self, base=WEB):
        self.base = base
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "ocr-e2e-browser"

    def url(self, path):
        return path if path.startswith("http") else self.base + path

    def get(self, path, **kw):
        kw.setdefault("timeout", 30)
        return self.s.get(self.url(path), **kw)

    def csrf_from(self, page_html, form_action=None):
        """The csrfmiddlewaretoken of the form posting to form_action (or the first form on the page)."""
        if form_action is not None:
            m = re.search(r'<form[^>]*action="' + re.escape(form_action) + r'"[^>]*>.*?'
                          r'name="csrfmiddlewaretoken" value="([^"]+)"', page_html, re.S)
            if m:
                return m.group(1)
        m = _CSRF_RE.search(page_html)
        assert m, f"no csrfmiddlewaretoken on the page:\n{page_html[:2000]}"
        return m.group(1)

    def submit(self, page, data, action=None, expect=200):
        """GET `page`, then POST `data` + its CSRF token to `action` (default: the page itself) with
        Referer: page, following redirects like a browser. Returns the final response."""
        r = self.get(page)
        assert r.status_code == 200, f"GET {page} -> {r.status_code}\n{r.text[:1500]}"
        token = self.csrf_from(r.text, action)
        r = self.s.post(self.url(action or page), data={"csrfmiddlewaretoken": token, **data},
                        headers={"Referer": self.url(page)}, timeout=30)
        if expect is not None:
            assert r.status_code == expect, f"POST {action or page} -> {r.status_code}\n{r.text[:3000]}"
        return r

    def csrf_cookie(self):
        token = self.s.cookies.get("csrftoken")
        if not token:
            self.get("/files/")   # any page with a form sets it
            token = self.s.cookies.get("csrftoken")
        assert token, "no csrftoken cookie"
        return token

    def api(self, method, path, body=None, referer="/files/"):
        """A JSON call the way static/js does it: session cookie + X-CSRFToken + same-origin Referer."""
        headers = {"Referer": self.url(referer)}
        if method != "GET":
            headers["X-CSRFToken"] = self.csrf_cookie()
        kw = {"headers": headers, "timeout": 30}
        if body is not None:
            kw["data"] = json.dumps(body)
            headers["Content-Type"] = "application/json"
        return self.s.request(method, self.url(path), **kw)

    def mqtt_token(self):
        r = self.api("GET", "/api/v1/mqtt/token", referer="/")
        assert r.status_code == 200, f"/api/v1/mqtt/token -> {r.status_code} {r.text[:500]}"
        return r.json()


def signup(person) -> Browser:
    email, name, password = person
    b = Browser()
    r = b.submit("/accounts/signup/", {"email": email, "display_name": name,
                                       "password1": password, "password2": password})
    assert urlsplit(r.url).path == "/", f"sign-up of {email} did not land on the dashboard: {r.url}\n{r.text[:2000]}"
    assert "Welcome! Your account is ready." in html.unescape(r.text)
    return b


def personal_workspace_id(b: Browser) -> str:
    r = b.get("/w/")
    assert r.status_code == 200, r.status_code
    ids = re.findall(r'href="/w/([0-9a-z]{26})/members/"', r.text)
    assert ids, r.text[:2000]
    return ids[0]


def job_status(b: Browser, job_id):
    """(badge label, terminal) from the job's HTMX status fragment."""
    r = b.get(f"/jobs/{job_id}/status")
    assert r.status_code == 200, (r.status_code, r.text[:500])
    m = re.search(r'<span class="badge [^"]*">(.*?)</span>', r.text, re.S)
    assert m, r.text
    # The fragment keeps polling (hx-get on its wrapper) until the job is terminal.
    return html.unescape(m.group(1)).strip(), "hx-get" not in r.text


# --- MQTT --------------------------------------------------------------------------------------------


class MqttUser:
    """A dashboard-like MQTT v5 client over ws, with the exact username/clientid/password from /mqtt/token."""

    def __init__(self, token_body):
        self.tok = token_body
        self.offset = token_body["server_time"] - time.time()
        self.seen: list = []
        self.connected = threading.Event()
        self.disconnected = threading.Event()
        self.connack = None
        self.disconnect_reason = None
        self.subacks: dict = {}
        self._suback_evt: dict = {}
        self._lock = threading.Lock()
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=token_body["client_id"], protocol=mqtt.MQTTv5,
                        transport="websockets", reconnect_on_failure=False)
        c.ws_set_options(path="/mqtt")
        c.username_pw_set(token_body["username"], token_body["token"])
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        c.on_subscribe = self._on_subscribe
        self.client = c
        CLIENTS.append(self)

    def _on_connect(self, client, userdata, flags, rc, props):
        self.connack = rc
        if not rc.is_failure:
            self.connected.set()
        else:
            self.disconnected.set()

    def _on_disconnect(self, client, userdata, flags, rc, props):
        self.disconnect_reason = rc
        self.connected.clear()
        self.disconnected.set()

    def _on_message(self, client, userdata, msg):
        try:
            body = json.loads(msg.payload)
        except ValueError:
            body = {"_raw": msg.payload[:200]}
        with self._lock:
            self.seen.append((msg.topic, body, bool(msg.retain)))

    def _on_subscribe(self, client, userdata, mid, rcs, props):
        self.subacks[mid] = rcs
        evt = self._suback_evt.get(mid)
        if evt:
            evt.set()

    def connect(self, timeout=15):
        """-> the CONNACK reason code; a refused CONNECT and a closed socket both come back as a failure."""
        self.client.connect(WS_HOST, WS_PORT, keepalive=30, clean_start=True)
        self.client.loop_start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.connected.wait(0.1):
                return self.connack
            if self.disconnected.is_set():
                return self.connack if self.connack is not None else self.disconnect_reason
        raise AssertionError("MQTT connect timed out")

    def subscribe(self, topic, timeout=10):
        """-> list of reason codes, or None if the broker dropped the connection instead of answering."""
        evt = threading.Event()
        rc, mid = self.client.subscribe(topic, qos=1)
        if rc != mqtt.MQTT_ERR_SUCCESS:
            return None
        self._suback_evt[mid] = evt
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if evt.wait(0.1):
                return self.subacks[mid]
            if self.disconnected.is_set():
                return None
        raise AssertionError(f"no SUBACK and no disconnect for {topic}")

    def find(self, pred):
        with self._lock:
            for item in self.seen:
                if pred(*item):
                    return item
        return None

    def wait_for(self, pred, timeout, desc):
        return wait_until(lambda: self.find(pred), timeout, desc, interval=0.05)

    def hub_ms(self):
        return int((time.time() + self.offset) * 1000)

    def send_cmd(self, device_id, type_, data=None, ts=None, cmd_id=None):
        cmd_id = cmd_id or uuid.uuid4().hex
        env = {"v": 1, "id": cmd_id, "ts": self.hub_ms() if ts is None else ts, "type": type_, "data": data or {}}
        props = Properties(PacketTypes.PUBLISH)
        props.MessageExpiryInterval = 60
        info = self.client.publish(t(device_id, "cmd"), json.dumps(env), qos=1, retain=False, properties=props)
        return cmd_id, info

    def resp(self, device_id, cmd_id, timeout=15):
        _, body, _ = self.wait_for(
            lambda topic, b, r: topic == t(device_id, "resp") and b.get("data", {}).get("req_id") == cmd_id,
            timeout, f"resp to {cmd_id}")
        return body["data"]

    def close(self):
        try:
            self.client.disconnect()
        finally:
            self.client.loop_stop()


@pytest.fixture(scope="module", autouse=True)
def _module_state():
    yield S
    for c in CLIENTS:
        try:
            c.close()
        except Exception:
            pass
    if TIMINGS:
        print("\nE2E timings (s): " + ", ".join(f"{k}={v}" for k, v in TIMINGS.items()))


_last_cmd = [0.0]


def command(device_id, type_, data=None, ts=None, user=None):
    """Send one command (as the owner by default) and return its resp data. Paced to < 4/s: the agent drops
    commands over 5 per rolling second (PROTOCOL.md section 2), which is not what these scenarios test."""
    user = user or need("owner_mqtt")
    gap = _last_cmd[0] + 0.3 - time.monotonic()
    if gap > 0:
        time.sleep(gap)
    _last_cmd[0] = time.monotonic()
    cmd_id, _ = user.send_cmd(device_id, type_, data, ts)
    return user.resp(device_id, cmd_id)


def upload_file(b: Browser, workspace_id, filename, content: bytes) -> str:
    """POST /api/v1/files -> PUT the blob -> POST complete, as static/js/upload.js does. Returns file_id."""
    r = b.api("POST", "/api/v1/files", {"workspace_id": workspace_id, "filename": filename, "size": len(content),
                                        "sha256": hashlib.sha256(content).hexdigest()})
    assert r.status_code == 201, f"create file -> {r.status_code} {r.text[:500]}"
    body = r.json()
    up = body["upload"]
    assert up["method"] == "PUT", up
    assert up["url"].startswith(SITE_URL + "/blob/"), up["url"]
    r = requests.put(local_url(up["url"]), data=content, headers=up.get("headers") or {}, timeout=30)
    assert r.status_code in (200, 201, 204), f"PUT blob -> {r.status_code} {r.text[:500]}"
    r = b.api("POST", f"/api/v1/files/{body['file_id']}/complete")
    assert r.status_code == 200, f"complete -> {r.status_code} {r.text[:500]}"
    assert r.json()["file"]["status"] == "complete", r.json()
    return body["file_id"]


def send_file(b: Browser, file_id, device_id, action) -> str:
    """The Send to printer form. Returns the job id (the form redirects to the job page)."""
    r = b.submit(f"/files/{file_id}/send", {"device": device_id, "action": action})
    m = re.fullmatch(r"/jobs/([0-9a-z]{26})/", urlsplit(r.url).path)
    assert m, f"send did not redirect to a job page: {r.url}\n{r.text[:3000]}"
    return m.group(1)


def wait_job(b: Browser, job_id, timeout=60):
    """Poll the job's status fragment until it's terminal; -> its label."""
    def done():
        label, terminal = job_status(b, job_id)
        return label if terminal else None
    return wait_until(done, timeout, f"job {job_id} to reach a terminal status", interval=0.5)


# --- 1. accounts ---------------------------------------------------------------------------------------


def test_1_signup_owner_viewer_outsider():
    wait_until(lambda: requests.get(WEB + "/healthz", timeout=5).status_code == 200, 60, "web /healthz")
    S["owner"] = signup(OWNER)
    S["viewer"] = signup(VIEWER)
    S["outsider"] = signup(OUTSIDER)
    # Each one is signed in as themselves.
    for key, (email, _, _) in (("owner", OWNER), ("viewer", VIEWER), ("outsider", OUTSIDER)):
        r = S[key].get("/accounts/settings/")
        assert r.status_code == 200 and email in r.text, (key, r.status_code, r.url)
    S["ws"] = personal_workspace_id(S["owner"])
    # A signed-out browser is sent to the login page.
    r = Browser().get("/", allow_redirects=False)
    assert r.status_code == 302 and "/accounts/login/" in r.headers["Location"], (r.status_code, r.headers)


# --- 2. pairing ---------------------------------------------------------------------------------------


def _enable_agent():
    conf = f"[remote]\nenabled: true\nhub_url: {SITE_URL}\nallow_insecure_http: true\n"
    agent_exec("sh", "-c", "cat > /config/remote.conf.tmp && mv /config/remote.conf.tmp /config/remote.conf",
               stdin=conf)


def test_2_pair_via_add_printer():
    owner, ws = need("owner", "ws")
    assert agent_json("/plugin-data/credentials.json") is None
    t0 = time.monotonic()
    _enable_agent()
    # The agent notices remote.conf within a few seconds, opens a claim and shows the code.
    pairing = wait_until(lambda: agent_json("/plugin-data/pairing.json"), 15, "the agent to write pairing.json",
                         interval=1.0)
    timing("enable_to_code", t0)
    code = pairing["code"]
    assert re.fullmatch(CODE_RE, code), pairing
    assert pairing["add_url"] == SITE_URL + "/printers/add/", pairing
    wait_until(lambda: code in pair_codes_shown(), 10, f"M117 Pair: {code} at the fake Moonraker")
    S["first_code"] = code

    # Step 1 -> 2: Add printer, type the code (lower case, no dash: the form normalizes it).
    r = owner.get("/printers/add/")
    assert r.status_code == 200 and f'value="{ws}"' in r.text, r.text[:2000]
    r = owner.submit("/printers/add/", {"code": code.replace("-", "").lower(), "workspace": ws})
    assert urlsplit(r.url).path == "/printers/add/confirm/", f"{r.url}\n{r.text[:3000]}"
    # Step 3 shows the claim.
    assert f'<dd class="claim__name">{PRINTER_NAME}</dd>' in r.text, r.text[:3000]
    r = owner.submit("/printers/add/confirm/", {})
    m = re.fullmatch(r"/printers/([0-9a-z]{26})/", urlsplit(r.url).path)
    assert m, f"Add printer did not land on the printer page: {r.url}\n{r.text[:3000]}"
    device_id = m.group(1)
    S["device_id"] = device_id
    t_added = time.monotonic()

    # The agent collects its credentials on the next poll (every 3 s).
    creds = wait_until(lambda: agent_json("/plugin-data/credentials.json"), 30, "credentials.json", interval=0.5)
    timing("added_to_credentials", t_added)
    assert creds["device_id"] == device_id and creds["hub_url"] == SITE_URL, creds
    assert creds["mqtt_url"] == "ws://emqx:8083/mqtt" and creds["topic_prefix"] == P, creds
    mode = agent_exec("stat", "-c", "%a", "/plugin-data/credentials.json").stdout.strip()
    assert mode == "600", mode
    S["creds"] = creds
    wait_until(lambda: agent_json("/plugin-data/pairing.json") is None, 10, "pairing.json to be removed")
    wait_until(lambda: any("M117 Remote: paired" in g for g in fake_log()["gcode"]), 10, "the paired prompt")

    wait_until(lambda: emqx_client(f"dev-{device_id}"), 60, "the agent to connect to EMQX", interval=0.5)
    timing("added_to_agent_connected", t_added)
    wait_until(lambda: t(device_id, "cmd") in emqx_subscriptions(f"dev-{device_id}"), 15,
               "the agent to subscribe to its cmd topic")

    # The owner's browser identity sees retained conn online and a status.
    tok = owner.mqtt_token()
    assert tok["ws_url"] == f"ws://localhost:{WS_PORT}/mqtt", tok["ws_url"]
    assert tok["username"].startswith("u-") and tok["client_id"].startswith(tok["username"] + "-"), tok
    assert [d for d in tok["devices"] if d["device_id"] == device_id] == [
        {"device_id": device_id, "name": PRINTER_NAME, "workspace_id": ws, "can_command": True}], tok["devices"]
    claims = jwt_claims(tok["token"])
    assert claims["username"] == tok["username"] and claims["clientid"] == tok["client_id"], claims
    acl = {(rule["action"], rule["topic"]) for rule in claims["acl"]}
    assert ("publish", t(device_id, "cmd")) in acl
    for leaf in ("status", "conn", "event", "resp"):
        assert ("subscribe", t(device_id, leaf)) in acl

    user = MqttUser(tok)
    rc = user.connect()
    assert not rc.is_failure, f"CONNACK {rc}"
    for leaf in ("conn", "status", "resp", "event"):
        rcs = user.subscribe(t(device_id, leaf))
        assert rcs is not None and not rcs[0].is_failure, f"subscribe {leaf}: {rcs} / {user.disconnect_reason}"
    S["owner_mqtt"] = user
    _, conn, retained = user.wait_for(lambda tp, b, r: tp == t(device_id, "conn") and b.get("data", {}).get("online"),
                                      30, "conn online")
    assert retained and conn["type"] == "conn" and conn["v"] == 1, conn
    _, st, retained = user.wait_for(lambda tp, b, r: tp == t(device_id, "status") and b.get("type") == "status",
                                    60, "a status message")
    assert retained, "status is published retained"
    data = st["data"]
    assert data["state"] == "standby" and data["klippy"] == "ready", data
    assert data["temps"] == EXPECTED_TEMPS, data["temps"]
    assert data["fans"] == {"fan": 0.25}, data["fans"]
    assert data["storage"]["free_mb"] == 10 * 1024, data["storage"]
    assert data["job"] is None and data["queue"] == {"state": "ready", "jobs": []}, data

    # The MQTT worker caches last_status and the online flag; the printer page renders them.
    def page_live():
        r = owner.get(f"/printers/{device_id}/")
        assert r.status_code == 200, r.status_code
        return r.text if ('data-online="true"' in r.text and 'data-state="standby"' in r.text) else None
    page = wait_until(page_live, 60, "the printer page to show the cached status", interval=1.0)
    timing("added_to_page_shows_status", t_added)
    text = html.unescape(page)
    assert 'data-field="state">Idle</span>' in text, "state badge"
    assert "55° · off" in text and "202° · off" in text and "31°" in text, "temperatures from last_status"
    assert "Nothing printing right now." in text
    assert 'data-cmd="estop"' in text, "the owner gets the controls"


# --- 3. commands from the owner's browser identity ----------------------------------------------------


def test_3a_ping():
    device_id = need("device_id")
    r = command(device_id, "ping")
    assert r["ok"] is True and r["result"] == {"pong": True}, r


def test_3b_print_pause_reaches_moonraker():
    device_id = need("device_id")
    before = len(fake_requests("POST", "/printer/print/pause"))
    r = command(device_id, "print.pause")
    assert r["ok"] is True, r
    assert len(fake_requests("POST", "/printer/print/pause")) == before + 1


def test_3c_temp_set_bed_60():
    device_id = need("device_id")
    r = command(device_id, "temp.set", {"heater": "heater_bed", "target": 60})
    assert r["ok"] is True, r
    assert "SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=60.0" in fake_log()["gcode"]


def test_3d_temp_set_999_is_bad_request():
    device_id = need("device_id")
    before = list(fake_log()["gcode"])
    r = command(device_id, "temp.set", {"heater": "heater_bed", "target": 999})
    assert r["ok"] is False and r["error"]["code"] == "bad_request", r
    assert fake_log()["gcode"] == before


def test_3e_gcode_disabled():
    device_id = need("device_id")
    before = list(fake_log()["gcode"])
    r = command(device_id, "gcode", {"script": "G28"})
    assert r["ok"] is False and r["error"]["code"] == "disabled", r
    assert fake_log()["gcode"] == before


def test_3f_stale_ts_rejected():
    device_id, user = need("device_id", "owner_mqtt")
    before = len(fake_requests("POST", "/printer/print/pause"))
    r = command(device_id, "print.pause", ts=user.hub_ms() - 10 * 60 * 1000)
    assert r["ok"] is False and r["error"]["code"] == "stale", r
    assert len(fake_requests("POST", "/printer/print/pause")) == before


def test_3g_estop_with_stale_ts_still_runs():
    device_id, user = need("device_id", "owner_mqtt")
    before = len(fake_requests("POST", "/printer/emergency_stop"))
    r = command(device_id, "estop", ts=user.hub_ms() - 10 * 60 * 1000)
    assert r["ok"] is True, r
    assert len(fake_requests("POST", "/printer/emergency_stop")) == before + 1


def test_3h_duplicate_id_gets_original_resp():
    """A re-sent id is not executed twice and gets the original resp back (PROTOCOL.md section 5)."""
    device_id, user = need("device_id", "owner_mqtt")
    before = len(fake_requests("POST", "/printer/print/pause"))
    first = command(device_id, "print.pause")
    assert first["ok"] is True, first
    cmd_id = first["req_id"]

    def resps():
        with user._lock:
            return [b["data"] for tp, b, _ in user.seen
                    if tp == t(device_id, "resp") and b.get("data", {}).get("req_id") == cmd_id]
    time.sleep(0.3)   # pacing (5 commands per rolling second), not a wait for a result
    user.send_cmd(device_id, "print.pause", cmd_id=cmd_id)
    second = wait_until(lambda: resps()[1] if len(resps()) > 1 else None, 15, "the duplicate's resp")
    assert second == first, (first, second)
    assert len(fake_requests("POST", "/printer/print/pause")) == before + 1


# --- 4. roles -------------------------------------------------------------------------------------------


def _member_row(page_html, email):
    for row in page_html.split("<tr>")[1:]:
        if email in row:
            return row
    raise AssertionError(f"{email} is not on the members page")


def test_4a_invite_viewer_and_accept():
    owner, viewer, ws, device_id = need("owner", "viewer", "ws", "device_id")
    r = owner.submit(f"/w/{ws}/members/", {"email": VIEWER[0], "role": "viewer"},
                     action=f"/w/{ws}/members/invite/")
    m = re.search(r'id="invite-link" type="text" readonly value="([^"]+)"', r.text)
    assert m, r.text[:3000]
    invite_url = html.unescape(m.group(1))
    assert re.fullmatch(re.escape(SITE_URL) + r"/w/invite/[^/]+/", invite_url), invite_url
    path = urlsplit(invite_url).path

    # Before accepting, the viewer can't see the printer.
    assert viewer.get(f"/printers/{device_id}/").status_code == 404
    r = viewer.get(path)
    assert r.status_code == 200 and "join as <strong>viewer</strong>" in r.text, r.text[:2000]
    r = viewer.submit(path, {})
    assert urlsplit(r.url).path == "/", r.url
    assert "as viewer" in html.unescape(r.text), r.text[:2000]

    r = owner.get(f"/w/{ws}/members/")
    assert ">Viewer</option>" in _member_row(r.text, VIEWER[0])
    r = viewer.get(f"/printers/{device_id}/")
    assert r.status_code == 200, r.status_code
    text = html.unescape(r.text)
    assert "You can watch this printer." in text and 'data-cmd="estop"' not in text
    S["viewer_joined"] = True


def test_4b_viewer_can_watch_but_not_command():
    device_id, viewer, owner_mqtt, _ = need("device_id", "viewer", "owner_mqtt", "viewer_joined")
    tok = viewer.mqtt_token()
    dev = [d for d in tok["devices"] if d["device_id"] == device_id]
    assert len(dev) == 1 and dev[0]["can_command"] is False, tok["devices"]
    acl = {(r["action"], r["topic"]) for r in jwt_claims(tok["token"])["acl"]}
    assert ("subscribe", t(device_id, "status")) in acl
    assert not any(a in ("publish", "all") for a, _ in acl), acl

    u = MqttUser(tok)
    rc = u.connect()
    assert not rc.is_failure, rc
    rcs = u.subscribe(t(device_id, "status"))
    assert rcs is not None and not rcs[0].is_failure, rcs
    u.wait_for(lambda tp, b, r: tp == t(device_id, "status") and b.get("type") == "status", 15,
               "the viewer to get the retained status")

    pauses = len(fake_requests("POST", "/printer/print/pause"))
    evil_id, _ = u.send_cmd(device_id, "print.pause")
    # deny_action = disconnect: the broker drops the publisher (or at least never delivers the command).
    disconnected = u.disconnected.wait(10)
    pong = command(device_id, "ping")   # anything the agent answered to evil_id would arrive before this
    assert pong["ok"] is True
    assert not owner_mqtt.find(lambda tp, b, r: b.get("data", {}).get("req_id") == evil_id), \
        "the agent answered the viewer's command"
    assert len(fake_requests("POST", "/printer/print/pause")) == pauses, "the viewer's pause reached Moonraker"
    assert disconnected, f"publishing cmd as a viewer did not get the client disconnected ({u.disconnect_reason})"


def test_4c_outsider_sees_nothing():
    device_id, outsider = need("device_id", "outsider")
    assert outsider.get(f"/printers/{device_id}/").status_code == 404
    assert outsider.get(f"/printers/{device_id}/remove/").status_code == 404
    tok = outsider.mqtt_token()
    assert tok["devices"] == [], tok["devices"]
    assert not any(device_id in r["topic"] for r in jwt_claims(tok["token"])["acl"])
    u = MqttUser(tok)
    assert not u.connect().is_failure
    rcs = u.subscribe(t(device_id, "status"))
    assert rcs is None or rcs[0].is_failure, f"the outsider subscribed to the status: {rcs}"
    if rcs is not None:
        time.sleep(1.0)   # give a wrongly granted retained message the chance to show up
        assert not u.find(lambda tp, b, r: tp == t(device_id, "status")), "got the retained status anyway"
    u.close()


# --- 5. files -------------------------------------------------------------------------------------------

SAFE_GCODE = (b"; e2e cube\nG28\nM140 S60\nM104 S200 ; hot end\nG1 X10 Y10 F3000\nG1 X20 Y20 E1.5\n"
              b"SET_HEATER_TEMPERATURE HEATER=heater_bed TARGET=55\nM84\n")


def test_5_file_send_queue():
    owner, ws, device_id = need("owner", "ws", "device_id")
    file_id = upload_file(owner, ws, "e2e_cube.gcode", SAFE_GCODE)
    S["file_id"] = file_id
    r = owner.get("/files/")
    assert r.status_code == 200 and "e2e_cube.gcode" in r.text

    t0 = time.monotonic()
    job_id = send_file(owner, file_id, device_id, "queue")
    label = wait_job(owner, job_id)
    timing("send_to_queued", t0)
    assert label == "In the printer's queue", label

    path = "remote/e2e_cube.gcode"
    r = requests.get(MR + "/_control/file", params={"path": path}, timeout=10)
    assert r.status_code == 200, f"Moonraker has no {path}: {fake_state()['files']}"
    assert r.content == SAFE_GCODE
    up = [u for u in fake_log()["uploads"] if u["path"] == path]
    assert len(up) == 1 and up[0]["fields"] == {"root": "gcodes", "path": "remote"}, up
    assert [j["filename"] for j in fake_state()["queue"]] == [path]
    adds = fake_requests("POST", "/server/job_queue/job")
    assert adds and adds[-1]["json"] == {"filenames": [path]}, adds

    # The job page and the printer page's activity list say the same.
    assert "In the printer&#x27;s queue" in owner.get(f"/jobs/{job_id}/").text
    activity = owner.get(f"/printers/{device_id}/").text
    assert "Sent e2e_cube.gcode" in activity and "In the printer&#x27;s queue</span>" in activity


def test_5b_viewer_cannot_send():
    """Added: a viewer gets 404 on the send form and on upload, like any lookup outside their rights."""
    viewer, ws, file_id, _ = need("viewer", "ws", "file_id", "viewer_joined")
    assert viewer.get(f"/files/{file_id}/send").status_code == 404
    r = viewer.api("POST", "/api/v1/files", {"workspace_id": ws, "filename": "v.gcode", "size": 3,
                                             "sha256": hashlib.sha256(b"G28").hexdigest()})
    assert r.status_code == 404, (r.status_code, r.text)


# --- 6. unsafe gcode ---------------------------------------------------------------------------------


def _unsafe_job(name, content, expect_in_description):
    owner, ws, device_id = need("owner", "ws", "device_id")
    uploads_before = len(fake_log()["uploads"])
    file_id = upload_file(owner, ws, name, content)
    job_id = send_file(owner, file_id, device_id, "queue")
    label = wait_job(owner, job_id)
    assert label == "Failed", label
    page = html.unescape(owner.get(f"/jobs/{job_id}/").text)
    assert "commands this printer is set to refuse" in page, page[-1500:]
    assert expect_in_description in page, expect_in_description
    assert len(fake_log()["uploads"]) == uploads_before, fake_log()["uploads"][uploads_before:]
    assert f"remote/{name}" not in fake_state()["files"]
    return label


def test_6a_unsafe_gcode_fails_job():
    _unsafe_job("e2e_evil.gcode", b"G28\nG1 X1 Y1\nRUN_SHELL_COMMAND CMD=x\n", "(line 3)")


def test_6b_shell_macro_from_klipper_config_fails_job():
    """Added: a macro that reaches RUN_SHELL_COMMAND (fake configfile: SHELLY) is blocked too (PROTOCOL.md 5.4)."""
    _unsafe_job("e2e_macro.gcode", b"G28\nshelly ; lower case\n", "(line 2)")


# --- 7. access changes revoke MQTT -------------------------------------------------------------------


def _member_id(owner, ws, email):
    r = owner.get(f"/w/{ws}/members/")
    m = re.search(rf'action="/w/{ws}/members/(\d+)/remove/"', _member_row(r.text, email))
    assert m, _member_row(r.text, email)
    return m.group(1)


def _connected_viewer(device_id):
    tok = S["viewer"].mqtt_token()
    u = MqttUser(tok)
    rc = u.connect()
    assert not rc.is_failure, rc
    rcs = u.subscribe(t(device_id, "status"))
    assert rcs is not None and not rcs[0].is_failure, rcs
    wait_until(lambda: emqx_client(tok["client_id"]), 10, "the viewer client in EMQX")
    return tok, u


def _assert_revoked(tok, u, t0, label):
    u.disconnected.wait(15)
    assert u.disconnected.is_set(), f"{label}: the viewer's MQTT connection was not kicked"
    timing(f"{label}_kick", t0)
    assert ("username", tok["username"]) in emqx_banned(), f"{label}: username {tok['username']} not banned"
    again = MqttUser(tok)
    rc = again.connect()
    assert rc is not None and rc.is_failure, f"{label}: the old token reconnected ({rc})"
    again.close()


def test_7a_role_change_revokes():
    """Added: viewer -> operator. The old (viewer) connection is kicked and banned; a new token can command."""
    owner, ws, device_id, _ = need("owner", "ws", "device_id", "viewer_joined")
    tok, u = _connected_viewer(device_id)
    mid = _member_id(owner, ws, VIEWER[0])
    t0 = time.monotonic()
    r = owner.submit(f"/w/{ws}/members/", {"role": "operator"}, action=f"/w/{ws}/members/{mid}/role/")
    assert "is now operator" in html.unescape(r.text), r.text[:2000]
    _assert_revoked(tok, u, t0, "role_change")
    fresh = S["viewer"].mqtt_token()
    assert fresh["username"] != tok["username"], "session version not bumped"
    assert [d["can_command"] for d in fresh["devices"] if d["device_id"] == device_id] == [True], fresh["devices"]
    # Back to viewer for 7b.
    owner.submit(f"/w/{ws}/members/", {"role": "viewer"}, action=f"/w/{ws}/members/{mid}/role/")
    S["viewer_mid"] = mid


def test_7b_remove_viewer_revokes():
    owner, ws, device_id, viewer = need("owner", "ws", "device_id", "viewer")
    mid = S.get("viewer_mid") or _member_id(owner, ws, VIEWER[0])
    tok, u = _connected_viewer(device_id)
    t0 = time.monotonic()
    r = owner.submit(f"/w/{ws}/members/", {}, action=f"/w/{ws}/members/{mid}/remove/")
    assert "no longer has access" in html.unescape(r.text), r.text[:2000]
    assert VIEWER[0] not in r.text.split("<h2>Invite someone</h2>")[0]
    _assert_revoked(tok, u, t0, "remove_member")
    fresh = viewer.mqtt_token()
    assert fresh["devices"] == [], fresh["devices"]
    assert not any(device_id in r["topic"] for r in jwt_claims(fresh["token"])["acl"])
    assert viewer.get(f"/printers/{device_id}/").status_code == 404
    # The owner's own connection is untouched by a change to someone else's access.
    assert command(device_id, "ping")["ok"] is True


# --- 7c. sending to an offline printer ---------------------------------------------------------------


def test_7c_send_to_offline_printer_fails_at_once():
    """Added: with the agent stopped the device page says Offline; sending is refused immediately and the job
    is Failed. The agent is started again afterwards for the scenarios that follow."""
    owner, ws, device_id, file_id = need("owner", "ws", "device_id", "file_id")
    clientid = f"dev-{device_id}"
    compose("stop", "agent", timeout=90)
    try:
        wait_until(lambda: emqx_client(clientid) is None, 30, "the agent to leave EMQX", interval=0.5)
        wait_until(lambda: 'data-online="false"' in owner.get(f"/printers/{device_id}/").text, 60,
                   "the printer page to show offline", interval=1.0)
        page = owner.get(f"/printers/{device_id}/").text
        assert 'data-field="state">Offline</span>' in page, "offline badge"

        r = owner.submit(f"/files/{file_id}/send", {"device": device_id, "action": "queue"}, expect=None)
        assert r.status_code == 409, (r.status_code, r.text[:1500])
        assert "Your printer is offline" in html.unescape(r.text), r.text[:2000]
        assert "/jobs/" not in urlsplit(r.url).path, r.url
        r = owner.get(f"/jobs/?device={device_id}")
        assert r.status_code == 200
        row = [x for x in r.text.split("<tr>") if "e2e_cube.gcode" in x and "badge" in x and "Failed" in x]
        assert row, "no Failed job for the offline send:\n" + r.text[:3000]
    finally:
        compose("start", "agent", timeout=90)
        _enable_agent()   # the container's start command resets remote.conf to enabled: false; credentials stay
    wait_until(lambda: emqx_client(clientid), 60, "the agent to reconnect to EMQX", interval=0.5)
    wait_until(lambda: 'data-online="true"' in owner.get(f"/printers/{device_id}/").text, 60,
               "the printer page to show online again", interval=1.0)


# --- 8. removing the printer ----------------------------------------------------------------------------


def test_8_remove_printer_revokes_and_agent_pairs_again():
    owner, device_id, creds, first_code = need("owner", "device_id", "creds", "first_code")
    clientid = f"dev-{device_id}"
    assert emqx_client(clientid), "the agent is not connected before removal"
    codes_before = len(pair_codes_shown())

    r = owner.get(f"/printers/{device_id}/remove/")
    assert r.status_code == 200 and PRINTER_NAME in r.text
    t0 = time.monotonic()
    r = owner.submit(f"/printers/{device_id}/remove/", {})
    assert urlsplit(r.url).path == "/", r.url
    assert "was removed" in html.unescape(r.text)
    assert owner.get(f"/printers/{device_id}/").status_code == 404

    wait_until(lambda: emqx_client(clientid) is None, 10, "the agent to be kicked")
    timing("remove_to_agent_kicked", t0)
    banned = emqx_banned()
    assert ("clientid", clientid) in banned and ("username", device_id) in banned, banned

    basic = base64.b64encode(f"{creds['device_id']}:{creds['device_secret']}".encode()).decode()
    r = requests.post(WEB + "/api/v1/devices/token", headers={"Authorization": f"Basic {basic}"}, timeout=10)
    assert r.status_code == 401, (r.status_code, r.text)

    # The agent's reconnect is refused (banned) -> it asks for a token -> 401 -> deletes its credentials and,
    # since enabled is still true, opens a new claim and shows a new code.
    wait_until(lambda: agent_json("/plugin-data/credentials.json") is None, 60,
               "the agent to delete credentials.json", interval=1.0)
    timing("remove_to_credentials_deleted", t0)
    pairing = wait_until(lambda: agent_json("/plugin-data/pairing.json"), 60, "a new pairing.json", interval=1.0)
    timing("remove_to_new_code", t0)
    assert pairing["code"] != first_code, pairing
    wait_until(lambda: len(pair_codes_shown()) > codes_before and pair_codes_shown()[-1] == pairing["code"], 10,
               "the new code on the printer screen")
    assert "unpaired or revoked" in logs("agent")
    assert emqx_client(clientid) is None, "the removed agent got back in"


# --- 9. staff portal isolation --------------------------------------------------------------------------


def test_9_staff_portal_only_on_admin():
    for path in ("/staff/", "/staff/login/"):
        r = requests.get(WEB + path, timeout=10, allow_redirects=False)
        assert r.status_code == 404, (path, r.status_code, r.headers.get("Location"))
    r = requests.get(ADMIN + "/staff/login/", timeout=10, allow_redirects=False)
    assert r.status_code == 200, (r.status_code, r.headers.get("Location"), r.text[:1000])
    assert 'type="password"' in r.text and "csrfmiddlewaretoken" in r.text, r.text[:2000]
    # /staff/ itself sends a signed-out visitor to the staff login.
    r = requests.get(ADMIN + "/staff/", timeout=10, allow_redirects=False)
    assert r.status_code == 302 and "/staff/login/" in r.headers["Location"], (r.status_code, r.headers)
