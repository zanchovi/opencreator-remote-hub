#!/bin/sh
# End-to-end run: build the hub image; start postgres, migrate, web (ROLE=public), admin (ROLE=admin), the MQTT
# worker, EMQX (production emqx.conf), a fake Moonraker and the real agent (python:3.8, ../opencreator-remote mounted
# read-only, or $OCR_AGENT_REPO); run pytest with OCR_E2E=1; then save every container log (and the fake Moonraker's
# request log) to tests/e2e/state/ and tear everything down, volumes too, pass or fail. Exit status is pytest's.
# Extra arguments go to pytest (e.g. -x, -k pairing).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
cd "$root"
if [ -x "$root/.venv/bin/python" ]; then PY="$root/.venv/bin/python"; else PY=python3; fi
compose="docker compose -f $here/docker-compose.e2e.yml"
services="postgres migrate web admin worker emqx fake-moonraker agent"

mkdir -p "$here/state"
rm -f "$here/state"/*.log "$here/state"/*.json
# Mounted into the emqx container (uid 1000), so world-readable. Must match EMQX_API_* in the compose file.
printf 'ocr-e2e:ocr-e2e-secret:administrator\n' > "$here/state/api_key.bootstrap"
chmod 644 "$here/state/api_key.bootstrap"

cleanup() {
  "$PY" -c 'import sys, urllib.request as u; sys.stdout.write(u.urlopen("http://127.0.0.1:27125/_control/log", timeout=5).read().decode())' \
    > "$here/state/fake-moonraker-control.json" 2>/dev/null || true
  for svc in $services; do
    $compose logs --no-color --timestamps "$svc" > "$here/state/$svc.log" 2>&1 || true
  done
  $compose down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT TERM
$compose down -v --remove-orphans >/dev/null 2>&1 || true
# Only the long-running services are waited for; postgres and the one-shot migrate start as their dependencies.
$compose up -d --build --wait --wait-timeout 300 web admin worker emqx fake-moonraker agent
OCR_E2E=1 "$PY" -m pytest "$here" -m e2e -v -p no:cacheprovider "$@"
