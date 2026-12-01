# Sourced by restore-from-backup-host.sh and backup.sh. The backup host is personal-host's `gpubackup` user
# (cloud/scripts/bootstrap_vm.py --tunnel-pubkey-file, same key as the reverse tunnels), whose only command is
# `put|get|list <name>`: put stores stdin (a complete gzip stream), get writes the newest backup to stdout (exit 3 when
# there is none). The deploy log is public: nothing here may print the host or its address.

BACKUP_SSH_PORT="${BACKUP_SSH_PORT:-22}"
BACKUP_SSH_USER="${BACKUP_SSH_USER:-gpubackup}"
BACKUP_NAME="${BACKUP_NAME:-litellm}"
BACKUP_KEY=/run/backup/ssh_key
BACKUP_KNOWN_HOSTS=/run/backup/known_hosts

# True when a backup host and the tunnel key are configured (both are empty with ENABLE_REVERSE_TUNNELS=false).
backup_host_configured() {
  [ -n "${BACKUP_SSH_HOST:-}" ] && [ -s "$BACKUP_KEY" ]
}

# backup_host_ssh put|get|list: runs it on the backup host (stdin/stdout pass through) and returns ssh's exit code
# (the remote command's, or 255 when ssh fails). ssh's own errors are printed with addresses redacted.
backup_host_ssh() {
  _dir="$(mktemp -d)"
  install -m 0600 "$BACKUP_KEY" "$_dir/id_key"
  _strict=accept-new
  _known_hosts=/backups/.known_hosts
  if [ -s "$BACKUP_KNOWN_HOSTS" ]; then
    install -m 0600 "$BACKUP_KNOWN_HOSTS" "$_dir/known_hosts"
    _known_hosts="$_dir/known_hosts"
    _strict=yes
  fi
  ssh -p "$BACKUP_SSH_PORT" -i "$_dir/id_key" -o IdentitiesOnly=yes -o BatchMode=yes -o LogLevel=ERROR \
    -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 \
    -o "StrictHostKeyChecking=$_strict" -o "UserKnownHostsFile=$_known_hosts" \
    "$BACKUP_SSH_USER@$BACKUP_SSH_HOST" "$@" 2>"$_dir/stderr"
  _rc=$?
  if [ -s "$_dir/stderr" ]; then
    _host_re="$(printf '%s' "$BACKUP_SSH_HOST" | sed 's/[^A-Za-z0-9-]/\\&/g')"
    sed -E -e "s/$_host_re/<backup-host>/g" -e 's/([0-9]{1,3}\.){3}[0-9]{1,3}/<ip>/g' "$_dir/stderr" >&2
  fi
  rm -rf "$_dir"
  return "$_rc"
}
