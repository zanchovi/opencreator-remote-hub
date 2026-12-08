# OpenCreator Remote hub

The self-hosted server for OpenCreator Remote, an opt-in "Bambu Handy"-style remote for OpenCreator (Klipper) printers. You run it; your printers and your users connect to it and to nothing else.

It is a Django 5.2 app. People use it through server-rendered pages (Django templates and HTMX); the only JSON endpoints are the ones the printer agent needs and a few for the dashboard's live updates.

The printer side is the [`remote` plugin](https://github.com/zanchovi/opencreator-remote) (repository `opencreator-remote`). It stays off until you pair it.

## Features

- **Workspaces and roles.** Every user gets a personal workspace and can create shared ones. Each member has one role per workspace:

  | Role | Can |
  |------|-----|
  | owner | everything: add and remove printers, manage members and roles, rename or delete the workspace |
  | operator | watch, send commands, upload files, start jobs |
  | viewer | watch only (status, events, job history) |

- **Pairing by code.** The printer shows an 8-character code (in a Mainsail/Fluidd dialog and on its screen). A workspace owner types it under *Add printer*, checks the printer's name, model and source IP, and clicks **Add**. Only someone who can see the printer can pair it.
- **Live status.** The dashboard shows state, progress, temperatures, fans, queue and free space, updating live over MQTT.
- **Commands.** Pause, resume, cancel, temperatures, queue control and emergency stop, sent from the browser over MQTT. The broker enforces roles: viewers cannot publish commands.
- **Send to printer.** Upload gcode (or `.3mf`) once, then send it to any printer in the workspace to store, queue or print. The printer downloads it from a short-lived pre-signed URL, checks it and starts it. Job history shows each step.
- **Notifications.** Optional email when a print finishes or fails, or a printer goes offline. Each member chooses in *Settings*. Needs SMTP.
- **Staff portal.** A separate, TOTP-protected portal for the hub operator: users, workspaces, printers, site invites and an audit log.

## Architecture

One image, two roles. `web` (`ROLE=public`) serves everything users and printers touch. `admin` (`ROLE=admin`) adds the staff portal and is never public.

```
 Browser (dashboard)                         Printer (remote plugin)
  | https  pages, /api/v1/mqtt/token          | https  /api/v1/devices/*  (pair, token)
  | wss    /mqtt  (user JWT)                  | wss    /mqtt  (device JWT)
  | PUT/GET pre-signed URL (files)            | GET    pre-signed URL (download)
  v                                           v
 +---------------------- Caddy :80/:443 (automatic TLS) ------------------------+
 |   /mqtt*  -> emqx:8083 (ws)        everything else -> web:8000               |
 +-----------------------------------------------------------------------------+
        |                                        |
        v                                        v
   EMQX 5.8.9  <--- fetches /.well-known/jwks.json ---  web (ROLE=public)  ---> PostgreSQL
   (JWT auth only,                                         |
    per-client ACL)  <--- bans/kicks (admin API) ----------+
        ^                                                  +--> files: local disk (data volume)
        | publishes cmd; reads                                      or Cloudflare R2 / S3
        | status, event, resp, conn
   worker (manage.py mqtt_worker) ---> PostgreSQL, SMTP (notification emails)

 Staff                                         [ Tailscale only ]
  | https  tailscale serve :8443  ->  127.0.0.1:8001  ->  admin (ROLE=admin, /<STAFF_PATH>/, TOTP)
```

- Only Caddy publishes ports (80 and 443). MQTT for browsers and printers is WSS on 443 at `/mqtt`, so one certificate covers everything. The broker and its admin API stay on the internal Docker network.
- The hub signs short-lived ES256 JWTs. EMQX fetches the public keys from `/.well-known/jwks.json` and uses each token's claims as the client's topic ACL. There is no other authenticator and no file ACL.
- The `admin` container is published only on `127.0.0.1:8001`, meant to be reached over Tailscale. Nothing user-facing is behind Tailscale.
- EMQX is pinned to 5.8.9, the last Apache-2.0 release (5.9 and later are BSL). See `deploy/README-emqx.md`.

## Security model

- **Passwords and sessions.** Argon2id, minimum length 10, Django server-side sessions (`HttpOnly`, `SameSite=Lax`, `Secure` over https), CSRF on every unsafe request. Repeated failed logins lock out the username and IP pair (django-axes).
- **Tenancy.** Every lookup is scoped to the user's workspaces and returns 404 otherwise, so a response never reveals whether an id exists. Actions check the role.
- **Printers are never trusted with identity.** A message is attributed to a device by its MQTT topic, never its payload, and all device text is rendered as text.
- **Tokens.** Browser tokens last 15 minutes, printer tokens 60. Removing a printer, changing a membership or role, changing a password or "log out everywhere" revokes MQTT access at the broker immediately (bans plus kicks), not just when the token expires.
- **Printers distrust commands too.** Anyone who may publish commands can make a printer run gcode, so the agent applies its own local policy (gcode scan, heater limits, download rules) whoever sent the command. See the plugin README.
- **Staff portal.** Not mounted on the public deployment at all; TOTP is mandatory; reachable only over Tailscale.
- **Secrets.** MQTT signing keys, the blob HMAC key and (if unset) the Django secret key are generated into the `data` volume with mode 0600. The hub refuses to start if a configured secret still contains `change-me`.
- **Abuse limits.** Rate limits on pairing, code entry, tokens, uploads, jobs and invites; per-workspace printer, upload and storage caps. See `docs/SELF-HOSTING.md`.
- **Strict headers.** HSTS, CSP with no inline script, `X-Frame-Options: DENY`.

The full design is in `docs/PROTOCOL.md`.

## Quick start

You need a Linux host with Docker (Compose v2) and `openssl`, a DNS name pointing at it, and ports 80 and 443 open.

```sh
cd deploy
HUB_DOMAIN=hub.example.com sh init.sh     # writes deploy/.env with random secrets
docker compose pull && docker compose up -d   # or --build to build the image yourself
docker compose logs migrate               # prints the first-admin setup link
```

Open the printed link (`https://hub.example.com/accounts/setup/<token>/`) to create the admin account. The link works once. Then pair a printer: in Mainsail or Fluidd set `hub_url: https://hub.example.com` and `enabled: true` in the printer's `remote.conf`, and type the code the printer shows under *Add printer*.

Everything else (staff portal over Tailscale, email, Cloudflare R2, backups, upgrades) is in [docs/SELF-HOSTING.md](docs/SELF-HOSTING.md).

## Development

Python 3.13 is what the image uses. From the repository root:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
DJANGO_DEBUG=1 .venv/bin/python manage.py migrate
DJANGO_DEBUG=1 .venv/bin/python manage.py runserver
```

`DJANGO_DEBUG=1` with no `DATABASE_URL` uses SQLite and local blob storage under `data/`, and runs the `admin` role so the staff portal is at `/staff/`. Without a broker, pages work but live updates and commands do not.

```sh
make test         # test suite on SQLite
make test-pg      # same suite against a throwaway PostgreSQL container (needs docker)
make broker-test  # broker conformance against the pinned EMQX image (needs docker)
make e2e          # full-stack run via tests/e2e/run.sh (needs docker)
make help         # list every target
```

`make up`, `make down` and `make logs` run the deployment in `deploy/`. `make lock` regenerates `requirements.lock` inside the pinned Python image.

## Links

- [docs/SELF-HOSTING.md](docs/SELF-HOSTING.md): deploy and operate the hub
- [docs/PROTOCOL.md](docs/PROTOCOL.md): the protocol between agent, hub and broker, and the reference hub's rules
- [deploy/README.md](deploy/README.md) and [deploy/README-emqx.md](deploy/README-emqx.md): the deployment files and the broker
- Printer plugin: `opencreator-remote` (https://github.com/zanchovi/opencreator-remote)

Security: see [SECURITY.md](SECURITY.md) for supported versions and how to report a vulnerability.

## License

GNU Affero General Public License v3.0 (AGPL-3.0). See [LICENSE](LICENSE).
