#!/bin/sh
# litellm-db: the postgres image's entrypoint, except that a first initialization that never finished is started over.
# The postgres image initializes only an empty data dir; a restore that could not reach the backup host (or a container
# stopped mid-restore) leaves .init-incomplete there, and without this the next start would skip initialization and run
# an empty database (which the daily backup would then push over the good backups).
set -eu
PGDATA="${PGDATA:-/var/lib/postgresql/data}"
if [ -f "$PGDATA/.init-incomplete" ]; then
  echo "[litellm-db] The first initialization did not finish (restore from the backup host); starting it over."
  find "$PGDATA" -mindepth 1 -delete
fi
exec docker-entrypoint.sh "$@"
