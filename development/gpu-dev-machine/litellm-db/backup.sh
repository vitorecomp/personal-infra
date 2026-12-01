#!/bin/sh
# litellm-db-backup container (user postgres): one pg_dump of LiteLLM's database a day into /backups (the VM's data
# disk, newest 7 kept) and a copy to the backup host (personal-host's gpubackup user keeps the newest 14), which is
# where a fresh disk restores from (restore-from-backup-host.sh).
# A day is measured from the newest local dump, so container restarts (any compose change recreates the stack)
# neither skip nor repeat one. A failed dump or push is retried hourly.
set -u
set -o pipefail
. /usr/local/lib/litellm-db/backup-host.sh

INTERVAL="${BACKUP_INTERVAL_SEC:-86400}"
KEEP_LOCAL="${BACKUP_KEEP_LOCAL:-7}"
FIRST_DELAY="${BACKUP_FIRST_DELAY_SEC:-900}" # a first start restores and LiteLLM migrates before the first dump
DIR=/backups
PUSHED="$DIR/.pushed" # name of the newest dump the backup host has

trap 'exit 0' TERM INT

dumps() { ls -1 "$DIR" 2>/dev/null | grep -E "^${BACKUP_NAME}-[0-9]{8}T[0-9]{6}Z\.sql\.gz\$" | sort -r; }
age_of_newest() {
  newest="$(dumps | head -n 1)"
  if [ -n "$newest" ]; then echo $(($(date +%s) - $(stat -c %Y "$DIR/$newest"))); else echo "$INTERVAL"; fi
}
# Sleeps in 60 s steps: keeps the healthcheck's heartbeat fresh and lets `podman stop` end it at once.
nap() {
  left="$1"
  while [ "$left" -gt 0 ]; do
    touch /tmp/heartbeat
    step=60
    [ "$left" -lt 60 ] && step="$left"
    sleep "$step" &
    wait $!
    left=$((left - step))
  done
  touch /tmp/heartbeat
}

dump() {
  file="${BACKUP_NAME}-$(date -u +%Y%m%dT%H%M%SZ).sql.gz"
  if pg_dump --no-owner --no-privileges | gzip -6 >"$DIR/.dump.tmp" && gzip -t "$DIR/.dump.tmp"; then
    mv "$DIR/.dump.tmp" "$DIR/$file"
    dumps | tail -n +$((KEEP_LOCAL + 1)) | while read -r old; do rm -f "$DIR/$old"; done
    echo "[litellm-db-backup] Dumped $file ($(wc -c <"$DIR/$file") bytes)."
  else
    rm -f "$DIR/.dump.tmp"
    echo "[litellm-db-backup] pg_dump failed; retrying in 1 h." >&2
    return 1
  fi
}

push() {
  newest="$(dumps | head -n 1)"
  [ -n "$newest" ] && [ "$(cat "$PUSHED" 2>/dev/null)" != "$newest" ] || return 0
  if ! backup_host_configured; then
    echo "[litellm-db-backup] No backup host configured: $newest stays on this VM only."
    echo "$newest" >"$PUSHED"
    return 0
  fi
  if out="$(backup_host_ssh put "$BACKUP_NAME" <"$DIR/$newest")"; then
    echo "$newest" >"$PUSHED"
    echo "[litellm-db-backup] Backup host: $out"
  else
    echo "[litellm-db-backup] Pushing $newest to the backup host failed (exit $?); retrying in 1 h." >&2
    return 1
  fi
}

echo "[litellm-db-backup] Daily dumps of '$PGDATABASE' to $DIR (newest $KEEP_LOCAL kept) and the backup host; first check in $((FIRST_DELAY / 60)) min."
nap "$FIRST_DELAY"
while :; do
  ok=true
  if [ "$(age_of_newest)" -ge "$INTERVAL" ]; then dump || ok=false; fi
  push || ok=false
  next=3600
  if $ok; then
    due=$((INTERVAL - $(age_of_newest)))
    [ "$due" -lt "$next" ] && next="$due"
    [ "$next" -lt 60 ] && next=60
  fi
  nap "$next"
done
