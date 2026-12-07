# Runs once, on first initialisation of an empty data directory.
# The application connects as `app`, which owns its database and nothing
# else: no SUPERUSER, CREATEDB, CREATEROLE or REPLICATION. The bootstrap
# superuser `postgres` is only reachable from inside this pod.
#
# Mounted read-only and NOT executable, so the image entrypoint sources this
# file; the subshell keeps `set -u` from leaking into the entrypoint, and a
# failure here still aborts initialisation (the entrypoint runs with -e).
(
  set -eu
  : "${APP_DB_PASSWORD:?APP_DB_PASSWORD must be set}"

  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
       --set=app_password="$APP_DB_PASSWORD" <<'SQL'
CREATE ROLE app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
  PASSWORD :'app_password';
CREATE DATABASE app OWNER app ENCODING 'UTF8';
REVOKE ALL ON DATABASE app FROM PUBLIC;
SQL
)
