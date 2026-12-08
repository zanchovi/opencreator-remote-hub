# Self-hosting the OpenCreator Remote hub

This guide takes you from an empty server to a hub with a first admin, a reachable staff portal, optional email and file storage, and a backup plan. Commands run from the `deploy/` directory of the hub repository unless stated otherwise. For how the pieces talk to each other, read the architecture section of `README.md` and `docs/PROTOCOL.md`.

## What runs

One image, started in several roles by `deploy/docker-compose.yml`. It is published for linux/amd64 and linux/arm64 as `ghcr.io/zanchovi/opencreator-remote-hub` (tags: `latest`, `sha-<commit>`, and release versions); it runs as an unprivileged user (uid 10001), never root. Set `HUB_IMAGE` in `.env` to pin a tag, or build it yourself from the `Dockerfile` with `docker compose build`:

| Service | What it is |
|---------|------------|
| `caddy` | The only public service. Ports 80 and 443, automatic TLS. Sends `/mqtt*` to EMQX and everything else to `web`. |
| `web` | `ROLE=public`: sign-up and login, workspaces, printers, files, the printer agent API, the JWKS. No staff routes exist here at all. No published ports. |
| `admin` | `ROLE=admin`: the staff portal at `/<STAFF_PATH>/` (default `/staff/`), TOTP required, plus every public page. Published on `127.0.0.1:8001` only. |
| `worker` | `manage.py mqtt_worker`: the hub's MQTT connection. Tracks printer state, moves jobs along, sends notification emails. |
| `migrate` | One-shot: `migrate`, `createcachetable`, `ensure_setup_token`. It prints the first-admin link. |
| `postgres` | PostgreSQL 16. |
| `emqx` | EMQX 5.8.9, the broker. Apache-2.0; 5.9 and later are BSL, so do not bump it without a licence review. See `deploy/README-emqx.md`. |

MQTT for both browsers and printers is WSS on port 443 at `/mqtt`. Nothing user-facing depends on Tailscale: only the staff portal does.

## Requirements

- A Linux host with Docker and Compose v2, and `openssl` (used by `init.sh`).
- A DNS name for the hub, for example `hub.example.com`, with an A (and AAAA, if you have IPv6) record pointing at the host.
- Ports 80 and 443 (TCP, and 443/UDP for HTTP/3) reachable from the internet. Caddy needs 80 and 443 to get its certificate. Printers and browsers connect to 443.
- Optional: a Tailscale install on the host (for the staff portal), an SMTP provider (email), a Cloudflare R2 bucket (file storage off the host).

Printers must be able to make outbound https/WSS connections to the hub and to the storage host. They open no listening ports.

## 1. Configure

```sh
cd deploy
sh init.sh
```

`init.sh` asks for the hub's public domain (or take it from `HUB_DOMAIN=hub.example.com sh init.sh`), copies `.env.example` to `.env` with a random value for every `change-me`, derives `SITE_URL`, `MQTT_URL`, `MQTT_WS_URL`, `DJANGO_ALLOWED_HOSTS` and `DATABASE_URL` from the domain, and writes `emqx/api_key.bootstrap`. It refuses to overwrite an existing `.env`; delete it by hand to start over. Neither file is committed (`deploy/.gitignore`).

Open `.env` and review it. The settings you will most likely touch are covered below. Every setting in `config/settings.py` can be set in `.env`, with one exception: the values listed under `x-django-env` and `environment:` in `docker-compose.yml` (`SITE_URL`, `DATABASE_URL`, `MQTT_URL`, `MQTT_WS_URL`, `REGISTRATION`, `STORAGE_BACKEND`, `CLIENT_IP_MODE`, `TRUSTED_PROXY_CIDRS`, `ROLE`, `DJANGO_ALLOWED_HOSTS` and a few more) win over `.env`. `REGISTRATION`, `STORAGE_BACKEND`, `CLIENT_IP_MODE`, `TRUSTED_PROXY_CIDRS`, `CLOUDFLARE_ORIGIN_SECRET` and the domain values are still taken from `.env` through `${...}` in the compose file (see "Client IP and proxies").

## 2. Start

```sh
docker compose pull && docker compose up -d
docker compose ps
```

Wait until `web` and `emqx` are healthy. The first build takes a few minutes. Caddy requests the certificate on first contact; if `https://<your domain>/healthz` does not answer, look at `docker compose logs caddy` (the usual causes are DNS not pointing at the host yet, or port 80 blocked).

## 3. Create the first admin

The `migrate` service prints a one-time setup link when no staff user exists:

```sh
docker compose logs migrate
```

```
First start: create the admin at https://hub.example.com/accounts/setup/<token>/
```

Open it, choose an email and a password (at least 10 characters), and you are the admin. The link works once and stops working as soon as the account exists. If you lost the link before using it, run `docker compose run --rm migrate` and read its output for a fresh one (`ensure_setup_token` replaces the old token while no staff user exists).

Alternative: `docker compose run --rm web python manage.py createsuperuser` creates a staff account from the terminal. That account has no verified email address, which matters once email is on (see below); prefer the setup link.

### Staff portal sign-in and TOTP

The setup link creates the account on the public site. The staff portal is a separate deployment (section 4). The first time you sign in there (`https://<tailnet host>:8443/staff/`) with email and password, it takes you to an enrollment page: scan the QR code with an authenticator app, confirm a code, and save the recovery codes it shows. After that, every sign-in asks for a 6-digit code (or a recovery code). Staff sessions last 12 hours. TOTP is mandatory; there is no way to skip it.

To make someone else staff, open the user in the portal (Users) and choose *Make staff*; they enroll TOTP on their first portal sign-in.

## 4. Reach the staff portal over Tailscale

The `admin` service is bound to `127.0.0.1:8001` on the Docker host and Caddy does not route to it. Expose it to your tailnet, and only your tailnet, from the host:

```sh
tailscale serve --bg --https=8443 http://127.0.0.1:8001
```

Then:

1. Find the host's tailnet name (`tailscale status`), for example `myhost.tailnet-name.ts.net`.
2. Set it in `.env`: `ADMIN_HOST=myhost.tailnet-name.ts.net`. This is what Django accepts as the host and what the CSRF check trusts.
3. Apply it: `docker compose up -d`.
4. Browse to `https://myhost.tailnet-name.ts.net:8443/staff/`. If you changed `STAFF_PATH`, use that instead of `staff`.

Tailscale terminates TLS and sends `X-Forwarded-Proto: https`, which the app needs for secure cookies. The compose file sets `ADMIN_SITE_URL` and `CSRF_TRUSTED_ORIGINS` to `https://<ADMIN_HOST>:8443`; if you serve on another port, edit them to match.

Rules that keep it safe:

- Never use `tailscale funnel`, which publishes to the whole internet.
- Never change the port mapping to `0.0.0.0` or `8001:8000`, and never add a Caddy route for it.
- `STAFF_PATH` is not a security control; the protection is TOTP plus network position.

Staff do not need to be on Tailscale for anything else. Users and printers only ever see the public hub.

## 5. Registration and invites

`REGISTRATION` in `.env` controls who can create an account:

| Mode | Behavior |
|------|----------|
| `invite` (default) | Sign-up needs an invite: a site invite from staff, or a workspace invite sent by a workspace owner. |
| `open` | Anyone can sign up. |
| `closed` | No sign-ups at all. Existing users keep working. |

Create a site invite (single use, bound to one email if you give one, valid 7 days by default):

```sh
docker compose exec web python manage.py create_invite
docker compose exec web python manage.py create_invite --email friend@example.com --days 14
```

It prints `Invite link (single use, expires in N days): https://hub.example.com/accounts/invite/<token>/`. Staff can do the same on the portal's Invites page, which also lists and revokes unused invites; with email configured and an address entered, the portal emails the link as well. Without email, copy the link and send it yourself. `--days` accepts 1 to 365.

Workspace invites are separate: an owner invites a person to a workspace from *Members*, with a role. In `invite` mode that invite also lets a new person sign up, but only with the invited email address. Without email, the owner copies the link from the confirmation page. After changing `REGISTRATION`, run `docker compose up -d`.

## 6. Email (optional)

The hub works without email. With it, you get verification, password reset and notifications.

### Settings

Set these in `.env` (all appear commented out in `.env.example`):

```
EMAIL_HOST=email-smtp.<region>.amazonaws.com
EMAIL_PORT=587
EMAIL_HOST_USER=<SMTP user name>
EMAIL_HOST_PASSWORD=<SMTP password>
DEFAULT_FROM_EMAIL=OpenCreator Remote <noreply@example.com>
# EMAIL_USE_TLS=1             (default; STARTTLS)
# STAFF_EMAIL=you@example.com (lockout alerts and server errors)
# REQUIRE_EMAIL_VERIFICATION=0 (see below)
```

Email counts as enabled as soon as `EMAIL_HOST` is set. Use port 587 with STARTTLS: there is no implicit-TLS (port 465) setting. Then apply it with `docker compose up -d` and send a test:

```sh
docker compose exec web python manage.py sendtestemail you@example.com
```

`SITE_NAME` (default `OpenCreator Remote`) is used in the subject lines and the From name fallback.

### DNS for Amazon SES

Mail from an unauthenticated domain goes to spam. For SES in a region you choose (identities, sandbox status and SMTP credentials are all per region; use the same region in `EMAIL_HOST`):

1. **Create a domain identity** in the SES console for `example.com` (not just one address, so any From address on the domain works). Choose Easy DKIM with RSA 2048-bit, and a custom MAIL FROM domain such as `mail.example.com`, with "Use default MAIL FROM domain" as the fallback behavior on MX failure.
2. **DKIM: three CNAME records.** The console shows the exact tokens. Create them as **DNS only** (if your DNS is on Cloudflare, grey cloud; a proxied CNAME answers with Cloudflare addresses and DKIM lookups fail):

   | Name | Type | Target |
   |------|------|--------|
   | `<token1>._domainkey.example.com` | CNAME | `<token1>.dkim.amazonses.com` |
   | `<token2>._domainkey.example.com` | CNAME | `<token2>.dkim.amazonses.com` |
   | `<token3>._domainkey.example.com` | CNAME | `<token3>.dkim.amazonses.com` |

3. **Custom MAIL FROM: MX and SPF on the subdomain.** This makes SPF align with your From domain:

   | Name | Type | Value |
   |------|------|-------|
   | `mail.example.com` | MX | `10 feedback-smtp.<region>.amazonses.com` |
   | `mail.example.com` | TXT | `v=spf1 include:amazonses.com ~all` |

   Use `mail.example.com` for nothing else.
4. **SPF, careful.** A name must have exactly one `v=spf1` TXT record, or SPF fails outright. Do not add a second one at the apex. If your domain already receives mail through another provider, leave its apex MX and SPF alone; the subdomain record above is all SES needs.
5. **DMARC.** Keep exactly one record at `_dmarc.example.com`. Start with `v=DMARC1; p=none; rua=mailto:<reports address>` and tighten (`quarantine`, then `reject`) only after the reports show every legitimate sender passing, because the policy covers the whole domain.
6. **Leave the SES sandbox.** A new account can only send to verified addresses. Request production access (mail type: transactional; use case: account and notification mail to people who signed up on your hub). Turn on the account-level suppression list for bounces and complaints.
7. **SMTP credentials.** SES console, SMTP settings, *Create SMTP credentials*. These are an SMTP user name and password, not an IAM key pair, and work only in that region. Put them in `EMAIL_HOST_USER` and `EMAIL_HOST_PASSWORD`.

Check the records:

```sh
dig +short CNAME <token1>._domainkey.example.com   # <token1>.dkim.amazonses.com.   (x3)
dig +short MX  mail.example.com                    # 10 feedback-smtp.<region>.amazonses.com.
dig +short TXT mail.example.com                    # "v=spf1 include:amazonses.com ~all"
dig +short TXT _dmarc.example.com                  # exactly one line, starting v=DMARC1
dig +short TXT example.com | grep -c 'v=spf1'      # 1 (never 2)
```

Then send a test message (above) and read the headers of what arrives: you want `spf=pass`, `dkim=pass` with `header.d=example.com`, and `dmarc=pass`. Any other SMTP provider works the same way: set the host, port, credentials and From address, and publish the SPF, DKIM and DMARC records it gives you.

### What changes when email is on

- **Email verification is required by default.** New accounts must click the emailed link before they can sign in. Set `REQUIRE_EMAIL_VERIFICATION=0` to turn that off. Verification is only enforced while email is enabled, so a hub without SMTP never locks anyone out. The setup-link admin is created already verified.
- **Password reset** by email works from the login page. Without email the page says it is unavailable, and staff generate a reset link for the user in the portal (a reason is required and is audited).
- **Invites** are emailed: workspace invites automatically, site invites from the portal when you enter an address.
- **Notifications:** each member can choose emails for print finished (default on), print failed (default on) and printer offline (default off) in *Settings*. The worker sends them, at most one of each kind per printer in a short interval.
- **Staff alerts:** with `STAFF_EMAIL` set, the hub emails lockouts and server errors there.

## 7. File storage

Uploaded gcode is stored either on the hub's disk (`local`, the default) or in an S3-compatible bucket such as Cloudflare R2. In both cases the browser uploads straight to a pre-signed URL and the printer downloads from a pre-signed URL; the hub never proxies file bytes through your printers' connection.

### Local (default)

`STORAGE_BACKEND=local`: blobs live in `/data/blobs` in the `data` volume and are served by the hub at `/blob/<key>?exp=...&sig=...`, signed with an HMAC key that the hub generates. Simple, but files are on the host and count toward its disk, and if the hub is behind Cloudflare's proxy, uploads larger than the plan's body limit (100 MB on Free and Pro) fail. That limit applies only to local uploads through a proxied hub; with R2 the upload goes to R2 directly.

### Cloudflare R2

1. In the Cloudflare dashboard, R2: create a bucket, for example `ocr-files`. Keep it private; do not enable public access or a custom public domain.
2. Note your account's S3 endpoint: `https://<account id>.r2.cloudflarestorage.com`.
3. R2, *Manage API tokens*: create an API token with **Object Read & Write** permission, scoped to that one bucket. Copy the access key id and the secret.
4. Set a **CORS policy** on the bucket (bucket *Settings*, *CORS Policy*) so the browser may upload and the dashboard may fetch:

   ```json
   [
     {
       "AllowedOrigins": ["https://hub.example.com"],
       "AllowedMethods": ["PUT", "GET"],
       "AllowedHeaders": ["Content-Type"],
       "MaxAgeSeconds": 3600
     }
   ]
   ```

   Use your hub's origin exactly (scheme and host, no trailing slash). Printers download with plain HTTPS from the agent, which is not subject to CORS.

   > **Needs a check against a real bucket.** This rule is derived from how the dashboard uploads (a cross-origin `PUT` of the file body from `static/js/upload.js`), not from a tested R2 deployment. After setting it, upload a small file in the dashboard; if the browser console shows a CORS error, look at the failing request's `Access-Control-Request-Headers` and add any header it lists to `AllowedHeaders`.
5. Set these in `.env` (commented out in `.env.example`):

   ```
   STORAGE_BACKEND=s3
   S3_ENDPOINT=https://<account id>.r2.cloudflarestorage.com
   S3_BUCKET=ocr-files
   S3_ACCESS_KEY=<access key id>
   S3_SECRET_KEY=<secret access key>
   S3_REGION=auto
   ```

   `S3_PUBLIC_ENDPOINT` defaults to `S3_ENDPOINT`. It is the host that signed URLs are made for, and the origin added to the page's `connect-src` Content Security Policy. Set it only if browsers and printers must reach the bucket under a different address than the hub does.
6. `docker compose up -d`, then upload a file in the dashboard and send it to a printer.

The bucket is used in path style (`<endpoint>/<bucket>/<key>`). Keys look like `w/<workspace id>/<file id>/<filename>`. The hub checks each upload's size when you finish it. Incomplete uploads are removed after 24 hours.

Switching backends later does not move existing files. Files in the old backend become unavailable, so choose before you have data you care about, or copy the objects across yourself.

## 8. Client IP and proxies

The hub rate-limits and locks out by client IP, so it must know the real one. `CLIENT_IP_MODE` has three values:

- **`proxy`** (the compose default): trust `X-Forwarded-For` only when the request comes from an address in `TRUSTED_PROXY_CIDRS`. Compose pins Caddy to `172.28.17.250` and sets `TRUSTED_PROXY_CIDRS: 172.28.17.250/32`. Set this to **exactly your proxy's address, never a whole network.** Anything that arrives through a published port reaches the container from the Docker bridge gateway (`172.28.17.1`). If you trust the whole `172.28.17.0/24`, anyone connecting from outside can send a forged `X-Forwarded-For` and be treated as any address, defeating the rate limits and lockouts. The default with an empty list trusts nothing.
- **`cloudflare`**: for a hub behind Cloudflare's proxy (orange cloud). The hub reads `CF-Connecting-IP`, but only from requests that carry a secret header that you have Cloudflare add, so a direct hit on your origin cannot forge it. All other requests get 403 (except `/healthz` and `/.well-known/jwks.json`, which the broker and probes reach internally).
- **`direct`**: use the TCP peer address. For development, or if nothing sits in front.

To run behind Cloudflare:

1. Generate a secret of at least 32 characters, for example `openssl rand -hex 32`, and put it in `.env` as `CLOUDFLARE_ORIGIN_SECRET=...`.
2. In Cloudflare, add a **Transform Rule, Modify Request Header** that sets the header `X-Origin-Secret` to that value on requests to your hub's hostname.
3. In `.env`, set `CLIENT_IP_MODE=cloudflare` (the compose file reads it from there). The hub refuses to start if the secret is missing or shorter than 32 characters. Leave the `admin` service on `direct`.
4. `docker compose up -d`.
5. Set Cloudflare SSL/TLS mode to **Full (strict)** so Cloudflare connects to Caddy over https with its certificate.

Cloudflare proxies WebSockets on 443, so MQTT over WSS at `/mqtt` goes through it too. I have not tested the full Cloudflare path end to end. If you only use Cloudflare for DNS (grey cloud), stay on `proxy`.

If you put a different reverse proxy in front of Caddy, run `proxy` mode with `TRUSTED_PROXY_CIDRS` set to that proxy's exact address, and make it overwrite `X-Forwarded-For`, never append to a client's value.

## 9. Limits and quotas

All of these can be changed in `.env`; apply with `docker compose up -d`. The fixed rate limits are listed after the table.

| Variable | Default | Meaning |
|----------|---------|---------|
| `MAX_WORKSPACES_PER_USER` | 10 | Shared workspaces one user can create. |
| `MAX_DEVICES_PER_WORKSPACE` | 50 | Printers per workspace. Also keeps a user's MQTT token under the broker's 64 KB packet limit. |
| `MAX_FILE_MB` | 512 | Largest single upload. |
| `WORKSPACE_QUOTA_MB` | 10240 | Stored plus pending file bytes per workspace. |
| `MAX_PENDING_UPLOADS` | 5 | Unfinished uploads per workspace. |
| `MAX_NEW_ACCOUNT_INVITES_PER_DAY` | 200 | Hub-wide cap on workspace invites to addresses with no account. |
| `UPLOAD_URL_TTL_S` | 900 | Lifetime of an upload URL. |
| `JOB_URL_TTL_S` | 900 | Lifetime of the download URL sent to a printer (clamped to 60 to 3600). |
| `USER_MQTT_TTL_S` | 900 | Browser MQTT token lifetime. |
| `DEVICE_MQTT_TTL_S` | 3600 | Printer MQTT token lifetime. |
| `SESSION_COOKIE_AGE` | 1209600 | Sign-in lifetime in seconds (two weeks). |

Fixed in code (not configurable), from `docs/PROTOCOL.md` section 6.2: pairing claims 10/min and 30/h per IP and 5000/h overall; claim polls 300/min per IP; code entry 10/min and 30/h per user and 60/min per IP; printer token requests 30/min per device and 60/min per IP; file creation 30/min per user and a 20 GiB daily upload budget per user; job creation 30/min per user; workspace invites 10/h and 30/day per sender, 30/day per workspace, 3/day per recipient; log out everywhere 3/h and password change 5/h; and five failed logins lock a username and IP for one hour. The MQTT worker drops more than 10 messages/s (burst 30) from one printer, and EMQX limits each client to 20 messages/s and 64 KB/s (`deploy/emqx/emqx.conf`).

## 10. Backups and restore

### Automated, encrypted backups

`python manage.py backup [--keep-days N] [--dry-run]` writes one archive, `ocr-backup-<UTC timestamp>.tar.age`, encrypted with [age](https://github.com/FiloSottile/age) to public keys you choose, so the place it is stored (an S3/R2 bucket, a disk) never sees plaintext. It exits non-zero on failure.

**Inside the archive:** `db.dump` (`pg_dump` custom format; or `db.sqlite3` on SQLite), `data/` (the whole DATA_DIR: signing keys, `state.json`, `blob_hmac.key`, a generated `secret_key`, local `blobs/`) and `MANIFEST.json`. Not included: `.env` / Kubernetes Secrets, the TLS certificates and EMQX's volumes (see the end of this section).

**1. Generate a key pair, once.**

```sh
age-keygen -o backup-key.txt     # prints "Public key: age1..."
```

Keep `backup-key.txt` **offline** (password manager, printed, a USB stick), never on the server, and never in the same bucket as the backups. Only the public `age1...` line goes into configuration. Without the private key a backup cannot be read; keep a copy somewhere other than the machine that runs the hub. Several recipients are allowed (comma-separated), for example a second key held by a colleague.

**2. Settings** (all optional except the recipients):

| Setting | Meaning |
|---------|---------|
| `BACKUP_AGE_RECIPIENTS` | comma-separated `age1...` public keys. Required |
| `BACKUP_TARGET` | `s3` or `local`. Default `s3` when `STORAGE_BACKEND=s3`, else set it |
| `BACKUP_S3_PREFIX` | key prefix in the bucket. Default `_backups/` |
| `BACKUP_LOCAL_DIR` | directory for `local` (compose sets `/backups`) |
| `BACKUP_KEEP_DAYS` | retention. Default 14; `--keep-days N` overrides |

**Retention:** each run prunes backups older than `BACKUP_KEEP_DAYS` (14) under the same prefix or directory. Keep an extra copy of one recent backup elsewhere if you need longer history.

**3a. Docker Compose.** Set `BACKUP_AGE_RECIPIENTS` (and `BACKUP_TARGET=local` unless you use S3) in `deploy/.env`, then:

```sh
docker compose --profile backup run --rm backup
```

The `backup` service is not started by `up`. It mounts the data volume read-only; with `BACKUP_TARGET=local` the archives go to the `backups` volume (`ocr_backups`), which is on the same disk as everything else, so copy them off the host (`docker run --rm -v ocr_backups:/b -v "$PWD":/o alpine cp -a /b/. /o/`). Run it nightly from the host's cron:

```sh
17 3 * * * cd /srv/opencreator/deploy && docker compose --profile backup run --rm -T backup >> /var/log/ocr-backup.log 2>&1
```

Check it with `--dry-run` first: `docker compose --profile backup run --rm backup python manage.py backup --dry-run`.

**3b. Kubernetes.** Add `components/backup` to your overlay and a `backup-config` ConfigMap holding `BACKUP_AGE_RECIPIENTS`; `overlays/example` shows both, and `k8s/README.md` has the one-off trigger. It runs as CronJob `backup` at 03:17 UTC, on the same node as the other hub pods because `hub-data` is ReadWriteOnce.

### Restore runbook

Do this on a machine that has the private key and `age`, `tar` and `pg_restore` (PostgreSQL client 16 or newer).

1. **Fetch and decrypt** (S3/R2: download `_backups/ocr-backup-<UTC>.tar.age` with your S3 tool first):

   ```sh
   mkdir restore && cd restore
   age -d -i ../backup-key.txt ../ocr-backup-<UTC>.tar.age | tar -x
   cat MANIFEST.json     # what and when; check it is the backup you expect
   ls                    # db.dump (or db.sqlite3), data/, MANIFEST.json
   ```

2. **Stop the hub**, so nothing writes while you restore: `docker compose stop web admin worker` (Kubernetes: `kubectl -n opencreator scale deploy web worker opencreator-admin --replicas=0`).

3. **Restore the keys and DATA_DIR first.** The signing keys in `data/` are what every issued token and every printer's session depend on. If you restore the database but not these, the hub generates new keys at start and **every printer must re-fetch its tokens**. Copy `data/` into the data volume, keeping ownership uid 10001:

   ```sh
   # Compose
   docker run --rm -v ocr_data:/data -v "$PWD/data":/restore:ro alpine \
     sh -c 'cp -a /restore/. /data/ && chown -R 10001:10001 /data'
   # Kubernetes: with the hub scaled down, copy through a throwaway pod that mounts PVC hub-data
   # (pinned to the same node), e.g. `kubectl cp` into it, then chown -R 10001:10001 /data.
   ```

4. **Restore PostgreSQL** into an empty or existing database (`--clean --if-exists` drops what it replaces; `--no-owner` keeps the restoring role as owner):

   ```sh
   # Compose
   docker compose up -d postgres
   docker compose exec -T postgres pg_restore --clean --if-exists --no-owner -U ocr -d ocr < db.dump
   # Kubernetes
   kubectl -n opencreator exec -i postgres-0 -- pg_restore --clean --if-exists --no-owner -U app -d app < db.dump
   ```

   For SQLite, copy `db.sqlite3` to the path in `DATABASE_URL` instead.

5. **Start the hub** (`docker compose up -d`, or scale the Deployments back to 1) and verify: `/healthz` returns 200, you can sign in to the staff portal, and a printer shows online within a few minutes (EMQX refreshes its JWKS every 5 minutes; `docker compose restart emqx` forces it). Run `docker compose --profile backup run --rm backup` once afterwards to confirm backups still work.

Practise this on a scratch machine before you need it: a backup you have never restored is a hope, not a backup.

Not covered by the archive: keep `deploy/.env` (or `k8s/secrets/*.env` and `k8s/overlays/local/`) and `deploy/emqx/api_key.bootstrap` separately, as below.

### Manual backups

Two things hold state. Back up both, plus your `.env`.

**1. The `data` volume** (`ocr_data` with the default project name). It is shared by `web`, `admin`, `worker` and `migrate` and contains:

- `keys/mqtt/` and `keys/api/`: the ES256 signing keys, and `state.json`;
- `blob_hmac.key`: signs local file URLs;
- `secret_key`: only if `DJANGO_SECRET_KEY` is unset (`init.sh` sets it in `.env`);
- `blobs/`: uploaded files, if you use local storage.

If you lose the signing keys, the hub generates new ones at its next start, but every issued token is now signed by a key the broker does not know. Everyone, browsers and printers, is disconnected until new tokens are issued from the new keys and EMQX refreshes its JWKS (it does so every 300 seconds). Printers and browsers fetch new tokens on their own; expect a few minutes of downtime rather than re-pairing, since pairing credentials are in the database. If you lose `blob_hmac.key`, already issued local file URLs stop working. If you lose a generated `secret_key`, everyone is signed out and outstanding verification and reset links die.

```sh
docker run --rm -v ocr_data:/data -v "$PWD":/backup alpine \
  tar czf /backup/ocr-data-$(date +%F).tgz -C /data .
```

Check the real volume name with `docker volume ls` if you changed the compose project name. The archive contains private keys; store it as carefully as `.env`.

**2. PostgreSQL** (accounts, workspaces, printers and their credential hashes, jobs):

```sh
docker compose exec -T postgres pg_dump -U ocr ocr | gzip > ocr-db-$(date +%F).sql.gz
```

Restore into a stopped hub with `gunzip -c ocr-db-<date>.sql.gz | docker compose exec -T postgres psql -U ocr ocr` on an empty database.

Also keep `deploy/.env` and `deploy/emqx/api_key.bootstrap` (regenerated from `.env` by `init.sh` only on a fresh `.env`). The `caddy-data` volume holds your TLS certificates; losing it only means Caddy fetches new ones. EMQX's volumes hold only retained status messages, which printers republish.

## 11. Key rotation

Rotate the MQTT signing key on a schedule, or at once if you suspect it leaked:

```sh
docker compose exec web python manage.py rotate_mqtt_keys
```

```
new MQTT signing key <kid>: published now, signs from <time>
```

The new public key goes into the JWKS immediately, but the hub only starts signing with it 600 seconds later, which is longer than EMQX's 300-second JWKS refresh, so no token is ever signed with a key the broker has not seen. The old key stays published until its longest-lived token has expired. Nothing needs restarting and nobody is disconnected: the running containers notice the new key on their own. Rotation protects against future tokens; it does not revoke tokens already issued (they expire within 15 or 60 minutes).

To change other secrets: `DJANGO_SECRET_KEY_FALLBACKS` takes a comma list of previous secret keys so old sessions and links stay valid while you move to a new `DJANGO_SECRET_KEY`.

## 12. Upgrading

```sh
git pull
cd deploy
docker compose pull && docker compose up -d   # or: docker compose up -d --build
docker compose logs migrate
```

The `migrate` service runs database migrations before `web`, `admin` and `worker` start. Back up first (section 10). Do not change the EMQX image tag without reading `deploy/README-emqx.md`, and run `make broker-test` from the repository root if you do. After an upgrade, check `docker compose ps` and sign in.

## 13. Troubleshooting

**General.** `docker compose ps` shows what is up. `docker compose logs -f web worker emqx caddy` shows what happened. Secrets are redacted in logs.

**The hub refuses to start with "change-me".** A secret in `.env` is still the placeholder. Run `init.sh` on a fresh `.env`, or replace the value by hand with `openssl rand -hex 24`.

**A printer can't connect.**
1. On the printer, run `oc-remote status --check`. "credentials accepted" means pairing is fine and the problem is the broker connection; "unpaired or revoked" means the hub does not know the printer any more (the agent re-pairs by itself while `enabled: true`).
2. From the printer's network, `https://<hub domain>/healthz` must answer `{"ok": true}`, and a WSS connection to `/mqtt` on port 443 must not be blocked or rewritten by a proxy. Check `docker compose logs emqx` for the connection attempt.
3. A mismatched `SITE_URL` breaks every connection: EMQX requires the JWT `iss` to equal `SITE_URL` exactly (no trailing slash, same scheme and host). The hub's `.env` value is passed to both.
4. A hub with a private CA needs `ca_file` set on the printer.

**Clock skew.** Tokens carry `iat` and `exp`. A printer whose clock is minutes off, or not yet synced after boot, can fail TLS or get rejected. `oc-remote status --check` prints `clock offset`. Fix NTP on the printer. On the hub host, keep time synced too (`timedatectl`); a skewed server clock makes EMQX reject every token.

**EMQX can't fetch the JWKS.** Symptom: every connection is refused with an authentication error, though the printer's credentials are accepted by `/devices/token`. EMQX reads `http://web:8000/.well-known/jwks.json` over the internal network, and the `web` container must accept `web` as a host. The compose file sets `DJANGO_ALLOWED_HOSTS` to `${HUB_DOMAIN},web,localhost,127.0.0.1` for it; if you edited that, restore the `web` entry. Test from the host:

```sh
docker compose exec web python -c "import urllib.request as u; print(u.urlopen('http://web:8000/.well-known/jwks.json').read().decode())"
```

It should print a JSON key set. Then check the broker logs and a newly created printer: `docker compose logs emqx | tail -50`. EMQX logs at `warning` level only; authentication failures are visible there.

**Everyone is disconnected after a restore or a volume loss.** See "Backups": the signing keys changed. Wait for EMQX's JWKS refresh (5 minutes) or restart it: `docker compose restart emqx`.

**The staff portal answers 400, or a login form says "CSRF verification failed".** `ADMIN_HOST` does not match the host you are browsing, or you are not using the `https://<ADMIN_HOST>:8443` address. Fix `.env`, `docker compose up -d`.

**Rate limits and lockouts hit the wrong people** (everyone is locked out together, or no one ever is). The client IP is wrong. Check section 8: in `proxy` mode `TRUSTED_PROXY_CIDRS` must be exactly the proxy's address.

**Uploads fail in the browser.** With R2: open the browser console. A CORS error means the bucket rule is missing or the origin does not match (section 7). With local storage behind Cloudflare: files over 100 MB are rejected by Cloudflare itself.

**Email isn't arriving.** `docker compose logs web worker | grep email_failed` shows the failing template and error type (recipients are hashed). Check credentials, port 587 egress, the SES sandbox, and the DNS records.

**Reset to a fresh state (destroys all data).** `docker compose down -v`, delete `deploy/.env` and `deploy/emqx/api_key.bootstrap`, and start from section 1.
