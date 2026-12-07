#!/bin/sh
# Broker conformance run: generate keys, start EMQX (production emqx.conf) + a static JWKS server,
# run pytest with OCR_BROKER_TEST=1, tear everything down.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
cd "$root"
if [ -x "$root/.venv/bin/python" ]; then PY="$root/.venv/bin/python"; else PY=python3; fi
compose="docker compose -f $here/docker-compose.test.yml"

"$PY" "$here/keys.py"
trap '$compose logs --no-color emqx > "$here/state/emqx.log" 2>&1 || true; $compose down -v --remove-orphans >/dev/null 2>&1 || true' EXIT
$compose down -v --remove-orphans >/dev/null 2>&1 || true
$compose up -d --wait
OCR_BROKER_TEST=1 "$PY" -m pytest "$here" -m broker -v "$@"
