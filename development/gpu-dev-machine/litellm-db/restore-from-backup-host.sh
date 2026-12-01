#!/bin/sh
# First start of litellm-db on an empty data dir only (the postgres image runs /docker-entrypoint-initdb.d/ then, as
# the postgres user, against a temporary server on its Unix socket: LiteLLM cannot connect until this finishes).
# Loads the newest daily backup from the backup host, so a fresh disk (stateless MIG) gets its keys, users and spend
# logs back.
#   no backup host configured, or no backup there yet  -> start with an empty database
#   backup host unreachable                            -> retry; then exit 1 with .init-incomplete left in the data dir,
#                                                         so the next container start (podman restarts it) wipes the
#                                                         half-initialized dir and tries again (entrypoint.sh)
#   backup cannot be loaded (psql error)               -> rolled back (one transaction), start with an empty database
set -u
. /usr/local/lib/litellm-db/backup-host.sh

touch "$PGDATA/.init-incomplete"
finish() { rm -f "$PGDATA/.init-incomplete" "${dump:-}" "${sql:-}"; exit 0; }

if ! backup_host_configured; then
  echo "[litellm-db] No backup host configured (BACKUP_SSH_HOST and the tunnel key): starting with an empty database."
  finish
fi

dump="$(mktemp)"
attempt=1
while :; do
  backup_host_ssh get "$BACKUP_NAME" >"$dump" && gzip -t "$dump" 2>/dev/null && break
  rc=$?
  if [ "$rc" -eq 3 ]; then
    echo "[litellm-db] The backup host has no backup of '$BACKUP_NAME' yet: starting with an empty database."
    finish
  fi
  if [ "$attempt" -ge 6 ]; then
    echo "[litellm-db] Could not fetch the newest backup from the backup host (exit $rc, $attempt attempts); the next start retries." >&2
    rm -f "$dump"
    exit 1
  fi
  attempt=$((attempt + 1))
  sleep 20
done

sql="$(mktemp)"
gunzip -c "$dump" >"$sql"
if psql -v ON_ERROR_STOP=1 --no-psqlrc --quiet --single-transaction \
     --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -f "$sql" >/dev/null; then
  echo "[litellm-db] Restored the newest backup from the backup host ($(wc -c <"$dump") bytes compressed)."
else
  echo "[litellm-db] The newest backup could not be loaded (rolled back): starting with an empty database." >&2
fi
finish
