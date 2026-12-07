# OpenCreator Remote protocol, v1

This is the contract between three parties:

- **Agent**: the `remote` OpenCreator plugin, a daemon on the printer.
- **Hub**: the self-hosted server. It handles accounts, pairing, JWT minting, file
  storage (pre-signed URLs) and the web dashboard.
- **Broker**: any MQTT 3.1.1/5 broker that authenticates clients by a JWT in the MQTT
  password and takes per-client topic ACLs from the JWT's claims. EMQX 5 is the reference.

Any server that implements the HTTP endpoints marked **[agent]** and runs a broker that
behaves like the one described here works with the stock agent. Every other hub endpoint is
an implementation detail of the reference hub.

All JSON is UTF-8. Timestamps are integer Unix **milliseconds** (`ts`) or integer Unix
**seconds** where a field name ends in `_at`. IDs are lowercase strings.

---

## 1. Identities and tokens

| Who | Long-lived credential | Short-lived MQTT credential |
|-----|-----------------------|-----------------------------|
| User | email + password → Django session (server-side, HttpOnly cookie) | user MQTT JWT, 15 min |
| Device (printer) | `device_id` + `device_secret` (from pairing) | device MQTT JWT, 60 min |
| Hub service | signing key (in-process) | hub MQTT JWT, 60 min, minted by itself |

### 1.1 Signing keys

- The hub signs every JWT with **ES256** (P-256). Each key has a `kid`.
- MQTT JWTs and API access JWTs use **separate key pairs** and different `aud` values
  (`ocr-mqtt` and `ocr-api`). Each verifier pins `alg=ES256` and checks `iss` and `aud`, so
  a token of one kind is never accepted as the other.
- `GET /.well-known/jwks.json` publishes **only the MQTT public keys** (current plus
  previous). The broker verifies MQTT JWTs against it.
- Private keys are PEM files in `DATA_DIR/keys/<api|mqtt>/` with mode 0600. They are never
  stored in the DB or in env vars, and the hub generates any that are missing at first start.
- Rotation: a new key is published in the JWKS 600 s (more than the broker's 300 s JWKS
  refresh interval) before the hub signs with it. The old key stays published for the longest token
  TTL after its last use.

### 1.2 MQTT JWT claims

```json
{
  "iss": "<HUB_PUBLIC_URL>",
  "aud": "ocr-mqtt",
  "sub": "device:<device_id>" | "user:<user_id>" | "hub",
  "iat": 1765000000,
  "exp": 1765003600,
  "jti": "<random>",
  "clientid": "<the only MQTT client id this token may use>",
  "username": "<the only MQTT username this token may use>",
  "acl": [ {"permission": "allow", "action": "publish"|"subscribe"|"all", "topic": "<filter>"}, ... ]
}
```

The broker MUST:
- verify the signature against the JWKS (ES256 only), plus `exp`, `iss` and `aud`;
- reject a connection whose client id or username differs from the `clientid` or `username`
  claim;
- authorize only what `acl` allows. Everything else is denied (`no_match = deny`, no file
  authorizer, no anonymous access);
- disconnect the client once `exp` passes (EMQX `disconnect_after_expire = true`). Clients
  reconnect with a fresh token before then;
- limit packets to 64 KB.

ACL rules use literal topics, with no wildcards except in the hub's own token. Every rule
that allows publishing to `cmd` sets `"retain": false`.

Client id and username conventions:

| sub | username | clientid |
|-----|----------|----------|
| `device:<id>` | `<id>` | `dev-<id>` |
| `user:<uid>` | `u-<uid>-<sv>` (sv = the user's session version) | `u-<uid>-<sv>-<random8>`. The hub chooses this and returns it with the token. |
| `hub` | `hub` | `hub-<instance>` |

ACLs (`P` = topic prefix, default `ocr/v1`):

| sub | publish | subscribe |
|-----|---------|-----------|
| device | `P/d/<id>/status`, `P/d/<id>/conn`, `P/d/<id>/event`, `P/d/<id>/resp` | `P/d/<id>/cmd` |
| user | `P/d/<id>/cmd` for each device in a workspace where the user is **owner or operator** | `P/d/<id>/status`, `/conn`, `/event`, `/resp` for each device in any workspace the user belongs to (viewers included) |
| hub | `P/d/+/cmd` | `P/d/+/status`, `P/d/+/conn`, `P/d/+/event`, `P/d/+/resp` |

**Tenancy.** Devices and files belong to a **workspace**. A user is a member of one or more
workspaces, with one role in each:

| Role | Can |
|------|-----|
| owner | everything: add and remove printers, manage members and roles, rename or delete the workspace |
| operator | watch, send commands, upload files, start jobs |
| viewer | watch only (status, events, job history) |

Every user gets a personal workspace at sign-up. A user token reflects the user's
memberships at mint time. When a membership is added, removed or changes role, or a device is
added or removed, the hub revokes the user's current MQTT tokens (§1.5) and the dashboard
fetches a new one.

**Every holder of a `cmd` publish right can make the printer run arbitrary gcode** (for
example by sending a print file). The agent therefore treats every command as untrusted and
enforces the local policy in §5.3 and §7, whoever sent it.

### 1.3 Pairing [agent]

The **printer** shows a code and the **user** types it into the dashboard, as Bambu does. No
SSH is needed, and a printer can only be paired by someone who can see it (its screen or its
web UI).

1. The user sets `hub_url` and `enabled: true` in `remote.conf` (in the Mainsail/Fluidd
   editor), or runs `oc-remote pair https://hub.example.com`. With no credentials, the agent
   opens a **claim**:

```
POST /api/v1/devices/claims
{"name": "<hostname>", "model": "Creator5Pro" | null, "agent_version": "1.0.0"}
→ 201 {"claim_id": "<ulid>", "claim_secret": "<43-char base64url>", "code": "ABCD-EFGH",
       "expires_at": 1765000600, "poll_interval": 3, "server_time": 1765000000,
       "add_url": "https://hub.example.com/printers/add"}
→ 429 rate limited
```

   The code is 8 characters from `ABCDEFGHJKMNPQRSTUVWXYZ23456789` and lives for 10 minutes.
   The hub stores only the SHA-256 of the code and of `claim_secret`.
2. The agent shows the code: as a Mainsail/Fluidd prompt dialog (`RESPOND TYPE=command
   MSG="action:prompt_..."`), on the printer screen (`M117 Pair: ABCD-EFGH`), and in its log.
   The dialog also shows `add_url`. When the code expires, the agent opens a new claim and
   shows the new code. It does this until the printer is paired or `enabled` is false.
3. In the dashboard, the user opens *Add printer*, picks a workspace (where they are owner),
   and types the code. The hub shows the claim's name, model, source IP and time. The user
   clicks **Add**, which binds the claim to the workspace and creates the device (`active`).
   Code entry is rate-limited (10/min per user, 300/min globally) and a wrong code always gets
   the same error.
4. The agent polls:

```
POST /api/v1/devices/claims/<claim_id>/poll
{"claim_secret": "..."}
→ 200 {"status": "waiting"}
→ 200 {"status": "paired", "device_id": "<ulid>", "device_secret": "<43-char base64url>",
       "mqtt_url": "wss://...", "topic_prefix": "ocr/v1", "workspace": "<workspace name>"}
→ 404 expired or unknown claim (the agent opens a new claim)
```

   If the `paired` response is lost (for example on weak Wi-Fi), the agent polls again with the
   same `claim_secret`. Until the device has fetched its first `/devices/token`, the hub rotates
   in a fresh `device_secret` and returns `paired` again; the old secret stops working. The first
   successful `/devices/token` deletes the claim. Polls of an attached claim stay valid until
   `expires_at` + 5 min, and the agent makes one last poll before replacing an expired code.
   A claim that was collected but whose device never fetched a token is purged after 1 h,
   together with that device. The agent writes the response to
   `$OC_PLUGIN_DATA/credentials.json` (0600), shows a prompt dialog "Added to <workspace>", and
   connects.

`oc-remote unpair` deletes the local credentials and calls `DELETE /api/v1/devices/self`
(Basic auth, §1.4), which revokes the device in the same way as §1.5. Pairing again always
creates a new `device_id`.

### 1.4 Device token [agent]

```
POST /api/v1/devices/token
Authorization: Basic base64(device_id:device_secret)
→ 200 {"token": "<device MQTT JWT>", "expires_in": 3600, "expires_at": 1765003600,
       "server_time": 1765000000,
       "mqtt_url": "mqtts://...", "username": "<device_id>", "client_id": "dev-<device_id>",
       "topic_prefix": "ocr/v1"}
→ 401 bad or revoked credentials. The agent logs "unpaired or revoked", stops trying until
      `remote.conf` or the credentials file changes, and does not retry in a loop.
```

The agent asks for a new token when 80 % of `expires_in` has passed, measured on the
monotonic clock. It then reconnects with the new token. It also keeps
`hub_offset = server_time - local_time`, and uses that offset in the §5 freshness check and
the `expires_at` check.

### 1.5 Revocation

A kick alone is not revocation, because the client would reconnect with its still-valid
token. The broker admin API (`EMQX_API_URL`, `EMQX_API_KEY`, `EMQX_API_SECRET`) is therefore
**required** by the reference hub.

- Deleting a device (owner, admin, or `DELETE /devices/self`): delete the secret hash, so
  `/devices/token` returns 401. Then add a ban on clientid `dev-<id>` and username `<id>`
  through `POST /api/v5/banned`, lasting until now + the device token TTL. Then kick the
  client (`DELETE /api/v5/clients/dev-<id>`).
- Password change, *log out everywhere*, deactivating a user, or any change to the user's
  access (membership added, removed or role changed; a device added to or removed from one
  of their workspaces): bump the user's `session_version`; ban username
  `u-<uid>-<old sv>` for the user MQTT token TTL and kick its clients. New tokens use the new
  session version, so the ban doesn't affect them. Password change and *log out everywhere*
  also end all of the user's Django sessions.
- If a ban call fails, the hub logs it at ERROR level and retries in the background until it
  succeeds or the ban window has passed.

---

## 2. Topics

`P` defaults to `ocr/v1`. Every message uses this envelope:

```json
{"v": 1, "id": "<uuid4 hex>", "ts": 1765000000000, "type": "<type>", "data": { ... }}
```

| Topic | Direction | QoS | Retained | Content |
|-------|-----------|-----|----------|---------|
| `P/d/<id>/conn` | agent → | 1 | yes | `type: "conn"`, `data: {"online": bool, "agent_version": "x"}`. The MQTT will (sent by the broker on unexpected disconnect) is `{"online": false}`. |
| `P/d/<id>/status` | agent → | 0 | yes | `type: "status"`, see §3 |
| `P/d/<id>/event` | agent → | 1 | no | `type` is one of §4 |
| `P/d/<id>/cmd` | user/hub → agent | 1 | **no** | `type` is one of §5. Senders set the MQTT5 message expiry interval to 60 s. |
| `P/d/<id>/resp` | agent → | 1 | no | `type: "resp"`, see §5.1 |

Agents MUST connect with `clean_start = true` (no persistent session), so commands sent
while the printer was offline are never delivered later. They MUST ignore retained messages
on `cmd`, unknown `v`, and unknown `type`, answering the last two with a `resp` carrying an
error. They process at most 5 commands per second and drop anything beyond that with an
error `resp`. They also drop any payload over 64 KB.

Consumers (hub, dashboard) attribute a message to a device **by its topic**, never by its
payload. Every string a device publishes (names, filenames, messages, errors) is untrusted
text and MUST be rendered as text, never as HTML.

---

## 3. Status

The agent publishes status every 2 s while a print is running or paused, otherwise every
30 s, and right away whenever `state` changes. Messages are rate-limited to 1 per second.

```json
{
  "state": "standby" | "printing" | "paused" | "complete" | "cancelled" | "error" | "offline_klippy",
  "message": "<print_stats.message or klippy state message, ≤200 chars>",
  "klippy": "ready" | "startup" | "shutdown" | "error" | "disconnected",
  "job": null | {
    "filename": "remote/benchy.gcode",
    "progress": 0.0-1.0,
    "print_duration_s": 123.4,
    "total_duration_s": 130.0,
    "eta_s": 3600 | null,
    "layer": {"current": 12, "total": 240} | null
  },
  "temps": {"extruder": {"actual": 210.1, "target": 210.0}, "heater_bed": {"actual": 60.0, "target": 60.0}, ...},
  "fans": {"fan": 0.0-1.0},
  "queue": {"state": "ready" | "loading" | "starting" | "paused", "jobs": [{"job_id": "...", "filename": "..."}]},
  "storage": {"free_mb": 1234},
  "agent": {"version": "1.0.0", "uptime_s": 100}
}
```

`temps` holds every Klipper object whose name starts with `extruder`, plus `heater_bed`,
`heater_generic *` and `temperature_sensor *`. Sensors have no `target`.

## 4. Events

| type | data |
|------|------|
| `print.started` | `{"filename"}` |
| `print.finished` | `{"filename", "result": "complete" \| "cancelled" \| "error", "print_duration_s", "message"}` |
| `download.progress` | `{"req_id", "filename", "received", "total"}`, at most 1 every 2 s |
| `download.finished` | `{"req_id", "filename", "ok": bool, "error": null \| {code, message}}` |
| `klippy.state` | `{"klippy"}` |

## 5. Commands

Every command message is a `cmd` envelope. The agent rejects (`resp` with `error.code`):
- `stale`: `|hub_now - ts| > 300 s`, where `hub_now` is local time + `hub_offset` (§1.4).
  The dashboard stamps `ts` using the `server_time` from `/mqtt/token`. This check does not
  apply to `estop`.
- `duplicate`: the `id` was seen in the last 1000 commands. The agent still re-sends the
  original response.
- `bad_request`: schema violation.
- `disabled`: the command is turned off in the agent config.
- `busy`: the printer state does not allow it, e.g. `print.start` while printing.

| type | data | result | notes |
|------|------|--------|-------|
| `ping` | `{}` | `{"pong": true}` | |
| `status.refresh` | `{}` | `{}` | publishes status at once |
| `print.pause` | `{}` | `{}` | Moonraker `POST /printer/print/pause` |
| `print.resume` | `{}` | `{}` | `/printer/print/resume` |
| `print.cancel` | `{}` | `{}` | `/printer/print/cancel` |
| `print.start` | `{"filename"}` | `{}` | file must exist under the gcodes root; `busy` unless standby/complete/cancelled; safety gate §5.3 |
| `files.list` | `{"path": "" \| "remote"}` | `{"files": [{"path","size","modified"}]}` | at most 500 newest; gcodes root only |
| `queue.list` | `{}` | `{"state","jobs"}` | `GET /server/job_queue/status` |
| `queue.add` | `{"filenames": ["..."]}` | `{}` | files must already exist |
| `queue.remove` | `{"job_ids": ["..."]}` | `{}` | |
| `queue.start` / `queue.pause` | `{}` | `{}` | `queue.start`: safety gate §5.3 |
| `temp.set` | `{"heater": "extruder", "target": 210}` | `{}` | see §5.3 |
| `job.download` | see §5.2 | `{"accepted": true}` | answered right away; progress via events |
| `gcode` | `{"script": "..."}` | `{}` | **disabled by default** (`allow_gcode: false`); ≤ 1000 chars; the §5.4 scan applies to it as well |
| `estop` | `{}` | `{}` | `POST /printer/emergency_stop`; always allowed |

### 5.1 Response

```json
{"v": 1, "id": "<new>", "ts": ..., "type": "resp",
 "data": {"req_id": "<cmd id>", "ok": true, "result": {...}}}
{"v": 1, "id": "<new>", "ts": ..., "type": "resp",
 "data": {"req_id": "<cmd id>", "ok": false, "error": {"code": "busy", "message": "printer is printing"}}}
```

Error codes: `stale`, `duplicate`, `bad_request`, `disabled`, `busy`, `not_found`,
`unsupported`, `moonraker` (Moonraker call failed; message carries its error), `internal`.

### 5.2 `job.download`

```json
{
  "url": "https://<account>.r2.cloudflarestorage.com/<bucket>/<key>?X-Amz-...",
  "expires_at": 1765000900,
  "filename": "benchy.gcode",
  "size": 1234567,
  "sha256": "<64 lowercase hex>",
  "action": "store" | "queue" | "print"
}
```

The agent:
1. rejects with `disabled` if `allow_remote_download` is false, or if `action` is `print` and
   `allow_remote_print` is false.
2. rejects with `bad_request` if `hub_now` > `expires_at`, if the URL is not `https://`
   (unless `allow_insecure_http: true`), if `size` > `max_download_mb`, or if
   `filename` fails sanitizing. Sanitizing takes the basename, allows `[A-Za-z0-9._ -]` only,
   requires one of the extensions `.gcode .gco .g .3mf`, and keeps the name at most 120 chars.
3. rejects with `busy` if another download is running (one at a time), or if free space on
   `/usr/data` < 2 × `size` + 200 MB.
4. **destination policy (SSRF):** resolves the URL host once and connects to that IP
   (SNI and hostname verification still use the hostname). It refuses loopback, RFC 1918,
   link-local (169.254/16, fe80::/10), CGNAT (100.64/10), ULA (fc00::/7), multicast and
   unspecified addresses. Exceptions are the host of `hub_url` and hosts in
   `download_allow_hosts`, so self-hosted LAN hubs keep working. It follows **no redirects**:
   a 3xx is the error `bad_response`. Error messages never contain the response body.
5. streams into `$OC_PLUGIN_DATA/tmp/`. It aborts if it receives more than `size` bytes,
   applies a 30 s read timeout, and checks the TLS certificate (with hostname) against the
   configured CA bundle.
6. checks the SHA-256 (mismatch: error `checksum`). For a `.3mf` it reads the zip central
   directory and rejects the file if the total uncompressed size of `Metadata/*.gcode` is
   over `max_download_mb`, or if free space < 2 × that size + 200 MB.
7. runs the gcode safety scan (§5.4) over the `.gcode` file, or over every
   `Metadata/*.gcode` inside the `.3mf`, streaming. On a violation it deletes the file and
   reports the error `unsafe_gcode`, with the first offending line number and command.
8. makes room under the quota: if `remote/` would grow past `max_remote_storage_mb`, it
   deletes the oldest files in `remote/` that are not in the job queue and not printing.
   If that is still not enough, the error is `quota`.
9. uploads the file to Moonraker as a streamed multipart `POST /server/files/upload`
   (root `gcodes`, path `remote`). Before uploading it asks `files.list` for a free name,
   adding `-1`, `-2`, … before the extension if needed. **Every later step uses the path
   Moonraker returns** (`item.path`), because OpenCreator converts `.3mf` uploads into a
   `.ufp` file.
10. `queue`: `POST /server/job_queue/job` with the returned path. `print`: if the §5.3 gate
    allows it and the printer is idle, it starts the print; otherwise it queues the file
    and says so in `download.finished` (`"queued_instead": true`).
11. deletes the temp file and sends `download.finished`. Logs record the URL without its
    query string.

Pre-signed URL TTL: the hub's `JOB_URL_TTL_S` (default 900, max 3600). If the URL expires
mid-download, the download fails with `error.code: "expired"`. The pre-signed URL is a GET for
exactly one object.

Error codes in `download.finished`: `expired`, `bad_response`, `blocked_destination`,
`too_large`, `checksum`, `unsafe_gcode`, `not_sliced` (a `.3mf` with no `Metadata/*.gcode`),
`quota`, `no_space`, `moonraker`, `internal`.

### 5.3 Safety gate and heater limits

- **Door:** if `door_sensor` names a Klipper object (for example
  `filament_switch_sensor door` or `gcode_button door`), then `print.start`, `queue.start`,
  `job.download` with `action: print` and `temp.set` with target > 0 return `busy`
  ("door open") while that object reports open/triggered. If `door_sensor` is empty, there
  is no door check.
- **`temp.set`:** `heater` must match `^[a-z0-9_ ]{1,40}$` **and** be in the current Klipper
  object list. `target` must be a finite number ≥ 0. Maximums: `extruder*` → `max_extruder_temp`,
  `heater_bed` → `max_bed_temp`, `heater_generic *` → `max_chamber_temp`. Any other heater
  is `bad_request`. The agent sends `SET_HEATER_TEMPERATURE HEATER=<name> TARGET=<%.1f>`
  from these validated values only.
- **Remote heat timeout:** when `temp.set` sets a target > 0 while no print is running, the
  agent sets that heater back to 0 after `remote_heat_timeout_min` (default 30), unless a
  print has started in the meantime.
- Filenames and other strings are passed to Moonraker only as URL-encoded query
  parameters or JSON, and are never put into gcode. Every file operation is under the
  Moonraker root `gcodes`.

### 5.4 Gcode safety scan

A remote command can make the printer run any gcode in a file, and on this firmware some
gcode reaches a root shell. The agent therefore scans every downloaded file, and the `gcode`
command, line by line. It strips `;` comments and matches the command word without regard to
case. Rejected:

- `RUN_SHELL_COMMAND`, `SAVE_CONFIG`, `FIRMWARE_RESTART`, `RESTART`, `SET_KINEMATIC_POSITION`,
  `SAVE_VARIABLE`, `SET_GCODE_VARIABLE`, plus anything in `blocked_gcode` (comma list in
  `remote.conf`);
- any gcode macro that reaches `RUN_SHELL_COMMAND`, directly or through other macros. The agent
  computes this from Klipper's `configfile.settings` when Klippy becomes ready, and always
  includes `OC_UPDATE`;
- `M104`/`M109`, `S` > `max_extruder_temp`; `M140`/`M190`, `S` > `max_bed_temp`;
  `M141`/`M191`, `S` > `max_chamber_temp`;
- `SET_HEATER_TEMPERATURE` with a `TARGET` over the maximum for its `HEATER` (or with an
  unknown heater);
- any line over 4096 bytes.

The scan is best-effort. It does not defend against a malicious owner, but it stops a stolen
token or a compromised hub from getting root through a print file.

---

## 6. Reference hub (Django)

The reference hub is a Django app. People use it through server-rendered pages (Django
templates + HTMX). The only JSON endpoints are the agent endpoints marked **[agent]** and a
few that the dashboard's JavaScript needs. Its users, workspaces, printers, files and jobs
are managed by staff in the staff portal (`/<STAFF_PATH>/` on the `ROLE=admin` deployment only;
TOTP required; `django.contrib.admin` is not installed).

### 6.1 JSON endpoints

Base `/api/v1`. Errors use `{"error": {"code", "message"}}`. "session" means the Django session
cookie plus the CSRF token (`X-CSRFToken` header) on unsafe methods.

| Method | Path | Auth | Body → Response |
|--------|------|------|-----------------|
| POST | `/devices/claims` | **[agent]** none | §1.3 |
| POST | `/devices/claims/<id>/poll` | **[agent]** claim secret | §1.3 |
| POST | `/devices/token` | **[agent]** Basic | §1.4 |
| DELETE | `/devices/self` | **[agent]** Basic | → 204, unpair (§1.5) |
| GET | `/mqtt/token` | session | → `{token, expires_in, expires_at, server_time, ws_url, username, client_id, topic_prefix, devices: [{device_id, name, workspace_id, can_command}]}` |
| POST | `/files` | session, operator+ | `{workspace_id, filename, size, sha256}` → 201 `{file_id, upload: {method: "PUT", url, headers, expires_at}}` |
| POST | `/files/<id>/complete` | session, operator+ | → 200 `{file}`. The hub HEADs the object and checks its size; on a mismatch it deletes the object and returns 400. |
| GET | `/.well-known/jwks.json` | none | JWKS (MQTT keys only) |
| GET | `/healthz` | none | `{ok: true}` |

Everything else (sign-up, login, password reset, workspaces, members, invites, *Add printer*,
printers, files, sending a file to a printer, job history, notification settings) is an HTML
page or an HTMX form post.

### 6.2 Rules

**Tenancy and authorization:** every object lookup is scoped to the workspaces the user
belongs to (`... WHERE workspace IN user's workspaces`), and returns 404 otherwise (never
403, so the response doesn't reveal whether the id exists). Actions check the role:
viewer < operator < owner. Sending a file to a printer requires operator+ in the workspace
that holds **both** the device and the file. Storage keys come from the DB, never from the
request.

**Accounts:** Django auth with a custom user model (login by email). Argon2id is the first
password hasher, and Django's password validators apply (min length 10). django-axes locks
out after repeated failed logins (per IP and username). Registration is `open`, `invite` or
`closed` (default `invite`; site invites are made by staff). Password reset and email
verification use email when SMTP is configured; without it, staff reset passwords in the
admin and invites are copyable links. The first admin is created with
`manage.py createsuperuser`, or on the web at `/accounts/setup/<token>/` with the one-time link the hub
prints to its log at first start.

**Sessions and CSRF:** Django sessions (`SESSION_COOKIE_SECURE`, `HttpOnly`,
`SameSite=Lax`), with `CsrfViewMiddleware` on every unsafe request. No token is stored in the
browser except the short-lived MQTT JWT, which is held in memory.

**Rate limits:** `apps/core/ratelimit.py` (DB-backed), so limits hold across worker processes:
- claims: 10/min and 30/h per IP, and 5000/h globally (only requests within their IP limits count);
- claim poll: 300/min per IP, then (after id validation) 120/min per claim;
- code entry: 10/min and 30/h per user, and 60/min per IP;
- device token: 30/min per device and 60/min per IP;
- file creation: 30/min per user, a per-user daily byte budget (20 GiB), `MAX_PENDING_UPLOADS`
  per workspace, and a `WORKSPACE_QUOTA_MB` storage quota;
- job creation: 30/min per user;
- workspace invites: 10/h and 30/day per sender, 30/day per workspace, 3/day per recipient,
  and 5/day to addresses with no account;
- log out everywhere: 3/h; password change: 5/h.

Logins are limited by django-axes.

**Capacity:** at most `MAX_DEVICES_PER_WORKSPACE` (50) printers per workspace. This also keeps
user JWTs under the broker's 64 KB packet limit. The MQTT worker drops a device's messages
beyond 10/s (burst 30) before any DB work. It writes last-seen at most every 30 s, and when its
queue is full it drops from the device with the most messages queued.

**Headers:** Django `SecurityMiddleware` (HSTS, nosniff, referrer policy) and
`XFrameOptionsMiddleware` (DENY), plus django-csp with
`default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self' <MQTT_WS_URL> <storage origin>; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`.
There is no inline script. Device-supplied strings are rendered with Django autoescaping in
templates and `textContent` in JavaScript, never as HTML.

**Live updates:** pages render the last known status from the DB (cached by the MQTT
worker). A small JavaScript module then fetches `/mqtt/token`, connects to the broker over WSS
and updates the page live. Commands (pause, resume, cancel, temperatures, e-stop) are
published by the browser over MQTT, and the broker ACL enforces roles. Jobs (send a file to a
printer) are created by a form post; the web process pre-signs the GET URL and publishes the
`job.download` command with the hub's MQTT identity.

**MQTT worker:** a separate process (`manage.py mqtt_worker`) holds the hub's MQTT
connection. It subscribes to `P/d/+/{conn,status,event,resp}`, attributes every message by
its topic, and does four things:
- updates Device online and last-seen;
- caches the last status, writing at most once every 30 s unless the state changes;
- moves Jobs through `sent → accepted | rejected; accepted → downloading → stored | queued | printing | failed`;
- sends notification emails (print finished or failed, printer offline) to members who
  opted in.

**Files and storage:** storage keys are `w/<workspace_id>/<file_id>/<sanitized filename>`.
The upload URL is a pre-signed PUT with a 15 min TTL, and the size limit `MAX_FILE_MB`
(default 512) applies at `POST /files`. Pending uploads are removed after 24 h. Backends:
`s3` (S3-compatible, e.g. Cloudflare R2: `S3_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY`,
`S3_SECRET_KEY`, `S3_REGION=auto`) or `local`. With `local`, the hub serves
`GET`/`PUT /blob/<key>?exp=<unix s>&sig=<hex>`, where
`sig = HMAC-SHA256(<DATA_DIR/blob_hmac.key>, method + "\n" + key + "\n" + exp)`. It compares
in constant time, validates `key` against
`^w/[0-9a-z]{26}/[0-9a-z]{26}/[A-Za-z0-9._ -]{1,120}$`, checks the resolved path is inside
`DATA_DIR/blobs`, and caps a PUT at the declared size. The hub sanitizes filenames the same
way the agent does (§5.2). It logs pre-signed URLs without their query string.

**Secrets:** missing secrets (MQTT signing keys in `DATA_DIR/keys/mqtt/`, the blob HMAC key,
`SECRET_KEY` if unset) are generated into `DATA_DIR` at first start with mode 0600. The hub
refuses to start if any configured secret contains `change-me`.

---

## 7. Agent configuration

`$OC_CONFIG_DIR/remote.conf` (editable in Mainsail/Fluidd), INI:

```ini
[remote]
# Turns the agent on. A fresh install writes enabled: false. With enabled: true and a hub_url
# but no credentials, the printer shows a pairing code (section 1.3).
enabled: false
# Your hub, e.g. https://hub.example.com. Set it here (Mainsail/Fluidd editor) or with `oc-remote pair <url>`.
hub_url:
# Overrides the mqtt_url the hub returns (optional).
mqtt_url:
# CA bundle for https and mqtts. Empty = /opt/etc/ssl/certs/ca-certificates.crt if present,
# else the bundle shipped with the plugin.
ca_file:
allow_gcode: false
allow_remote_print: true
allow_remote_download: true
allow_insecure_http: false
# Extra hosts the agent may download from even if they resolve to private addresses (comma list).
download_allow_hosts:
max_download_mb: 512
max_remote_storage_mb: 2048
max_extruder_temp: 300
max_bed_temp: 120
max_chamber_temp: 70
remote_heat_timeout_min: 30
# Klipper object that reports the door state; empty = no door check.
door_sensor:
# Extra gcode commands to reject in downloaded files (comma list).
blocked_gcode:
```

TLS: the agent always verifies certificates and hostnames. There is no setting to turn that
off; a private CA goes in `ca_file`. On a TLS error (for example a clock not yet synced right
after boot) it backs off (5 s doubling to 5 min) and tries again.

Credentials live in `$OC_PLUGIN_DATA/credentials.json` (0600), never in `remote.conf`.

The agent only makes outbound connections (https to the hub and the storage URL, mqtts to the
broker). It opens no listening socket. It reaches Moonraker only at `OC_MOONRAKER_URL`
(loopback by default).

---

## 8. Broker hardening (reference deployment)

- The JWT authenticator (JWKS from the hub, `from = password`, ES256) is the **only**
  authenticator. Anonymous access is off.
- `authorization.no_match = deny`, `deny_action = disconnect`, the file authorizer is
  removed, and the authz cache is disabled.
- `verify_claims`: `aud = ocr-mqtt`, `iss = <HUB_PUBLIC_URL>`, `clientid = ${clientid}`,
  `username = ${username}`.
- `disconnect_after_expire = true`. Max packet size 64 KB. Retained-message limits are
  enabled.
- Per-client limiter on every listener: `messages_rate = 20/s`, `bytes_rate = 64KB/s`. EMQX slows
  a client down rather than disconnecting it.
- Public listeners: MQTT over secure WebSocket on 443 (`wss://<hub domain>/mqtt`, TLS
  terminated by the reverse proxy) is the default for both agents and browsers, so one
  certificate covers everything. MQTT over TLS on 8883 is optional. Plain 1883/8083, the dashboard (18083) and the REST API are bound to
  the internal network or 127.0.0.1. The dashboard password and API key are generated at first
  start.
- Conformance test (in the hub repo): a user token cannot subscribe to `#`, to
  `ocr/v1/d/+/status`, or to another user's device; it cannot publish retained to `cmd`;
  a device token cannot subscribe to another device's `cmd`; and a client id other than the
  claimed one is refused.
