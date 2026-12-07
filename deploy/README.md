# Deployment files

The reference self-hosted deployment of the OpenCreator Remote hub: Docker Compose with Caddy (TLS), the hub in two roles (`web`, `admin`), the MQTT `worker`, PostgreSQL and EMQX 5.8.9.

The full guide is [../docs/SELF-HOSTING.md](../docs/SELF-HOSTING.md): DNS, first admin, the staff portal over Tailscale, email, Cloudflare R2, backups, upgrades and troubleshooting. Broker notes are in [README-emqx.md](README-emqx.md).

Quick start, from this directory (needs Docker with Compose v2, `openssl`, a DNS name pointing at the host, ports 80 and 443 open):

```sh
HUB_DOMAIN=hub.example.com sh init.sh        # writes .env and emqx/api_key.bootstrap
docker compose pull && docker compose up -d   # or --build to build the image yourself
docker compose logs migrate                  # first-admin setup link: /accounts/setup/<token>/
tailscale serve --bg --https=8443 http://127.0.0.1:8001   # staff portal, tailnet only; set ADMIN_HOST in .env
```

Never publish the `admin` service (port 8001 stays on 127.0.0.1) and never use `tailscale funnel` for it.
