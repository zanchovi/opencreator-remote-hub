#!/bin/sh
# Generate deploy/.env (random secrets, domain-derived URLs) and the EMQX API key bootstrap file.
# Refuses to overwrite an existing .env.
set -eu
cd "$(dirname "$0")"

if [ -e .env ]; then
  echo "init.sh: .env already exists, refusing to overwrite it (remove it by hand to start over)." >&2
  exit 1
fi
command -v openssl >/dev/null || { echo "init.sh: openssl is required" >&2; exit 1; }

domain=${HUB_DOMAIN:-}
if [ -z "$domain" ]; then
  printf 'Public domain name for the hub (e.g. hub.example.com): '
  read -r domain
fi
case "$domain" in
  ""|*[!A-Za-z0-9.-]*) echo "init.sh: invalid domain '$domain'" >&2; exit 1 ;;
esac

# One password, used both by the postgres service and in DATABASE_URL.
pgpass=$(openssl rand -hex 24)

umask 077
: > .env.tmp
trap 'rm -f .env.tmp' EXIT
while IFS= read -r line; do
  case "$line" in
    HUB_DOMAIN=*) line="HUB_DOMAIN=$domain" ;;
    SITE_URL=*) line="SITE_URL=https://$domain" ;;
    MQTT_URL=*|MQTT_WS_URL=*) line="${line%%=*}=wss://$domain/mqtt" ;;
    DJANGO_ALLOWED_HOSTS=*) line="DJANGO_ALLOWED_HOSTS=$domain" ;;
    POSTGRES_PASSWORD=*) line="POSTGRES_PASSWORD=$pgpass" ;;
    DATABASE_URL=*) line="DATABASE_URL=postgres://ocr:$pgpass@postgres:5432/ocr" ;;
    *change-me*) line=$(printf '%s' "$line" | sed "s/change-me/$(openssl rand -hex 24)/") ;;
  esac
  printf '%s\n' "$line" >> .env.tmp
done < .env.example
mv .env.tmp .env
if grep -q 'change-me' .env; then
  echo "init.sh: .env still contains 'change-me' placeholders after generation:" >&2
  grep -n 'change-me' .env | cut -d= -f1 >&2
  exit 1
fi

key=$(sed -n 's/^EMQX_API_KEY=//p' .env)
secret=$(sed -n 's/^EMQX_API_SECRET=//p' .env)
# Mounted into the emqx container, which runs as uid 1000, so it must be world-readable.
# The directory deploy/ should not be readable by untrusted local users.
printf '%s:%s:administrator\n' "$key" "$secret" > emqx/api_key.bootstrap
chmod 644 emqx/api_key.bootstrap

echo "Wrote deploy/.env and deploy/emqx/api_key.bootstrap for https://$domain"
echo "Next: docker compose up -d --build"
echo "Then: docker compose logs migrate   (the first-admin setup link)"
