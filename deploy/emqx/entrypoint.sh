#!/bin/sh
# Render the read-only emqx.conf template, then hand over to the stock EMQX entrypoint.
set -eu
: "${SITE_URL:?SITE_URL is required}"
case "$SITE_URL" in
  https://*|http://*) ;;
  *) echo "SITE_URL must start with https:// or http://" >&2; exit 1 ;;
esac
case "$SITE_URL" in
  *[!A-Za-z0-9:/._-]*) echo "SITE_URL contains unexpected characters" >&2; exit 1 ;;
esac
for v in EMQX_DASHBOARD__DEFAULT_PASSWORD EMQX_NODE__COOKIE; do
  eval "val=\${$v:-}"
  case "$val" in
    *change-me*) echo "$v still has the 'change-me' placeholder; run deploy/init.sh or set a real secret" >&2; exit 1 ;;
  esac
done
sed "s|__SITE_URL__|${SITE_URL%/}|" /opt/emqx/etc-template/emqx.conf > /opt/emqx/etc/emqx.conf
exec /usr/bin/docker-entrypoint.sh /opt/emqx/bin/emqx foreground
