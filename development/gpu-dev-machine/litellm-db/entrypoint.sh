#!/bin/sh
# litellm-db: the postgres image's entrypoint, with two steps before it on an existing data dir.
#  1. A first initialization that never finished is started over. The postgres image initializes only an empty data
#     dir; a restore that could not reach the backup host (or a container stopped mid-restore) leaves .init-incomplete
#     there, and without this the next start would skip initialization and run an empty database (which the daily
#     backup would then push over the good backups).
#  2. The role's password is set to POSTGRES_PASSWORD (derived from LITELLM_MASTER_KEY by deploy_gpu_stack.sh), in
#     single-user mode before the server listens: the image applies it only when it initializes, so a changed value
#     would otherwise lock LiteLLM out.
set -eu
PGDATA="${PGDATA:-/var/lib/postgresql/data}"
if [ -f "$PGDATA/.init-incomplete" ]; then
  echo "[litellm-db] The first initialization did not finish (restore from the backup host); starting it over."
  find "$PGDATA" -mindepth 1 -delete
fi
if [ "${1:-}" = "postgres" ] && [ -s "$PGDATA/PG_VERSION" ] && [ "$(id -u)" = 0 ]; then
  pw="$(printf '%s' "$POSTGRES_PASSWORD" | sed "s/'/''/g")"
  user="$(printf '%s' "$POSTGRES_USER" | sed 's/"/""/g')"
  if printf '%s\n' "ALTER ROLE \"$user\" PASSWORD '$pw';" \
       | gosu postgres postgres --single -D "$PGDATA" "$POSTGRES_DB" >/dev/null 2>&1; then
    echo "[litellm-db] Role password set from POSTGRES_PASSWORD."
  else
    echo "[litellm-db] Could not set the role password in single-user mode; LiteLLM may be refused." >&2
  fi
fi
exec docker-entrypoint.sh "$@"
