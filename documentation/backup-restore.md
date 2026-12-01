# Backup & Restore

The GCE VM `personal-host` backs up both stacks with [`cloud/scripts/backup_stack.py`](../cloud/scripts/backup_stack.py),
shipped to `/opt/stacks/.ops/` by `deploy_stack.py` and run daily (03:17 UTC ± 15 min) by the
`stack-backup@<stack>.timer` unit that `bootstrap_vm.py` installs.

All stacks write to one GCS bucket, **`gs://$BACKUP_BUCKET`** (project `$GCP_PROJECT_ID`,
`us-central1`, inside the 5 GB free tier), one restic repository per stack. VMs authenticate with HMAC keys
of the `stack-backup-writer` service account (S3-compatible API), one key per VM.

| Stack | VM | What is backed up | restic repository |
| :--- | :--- | :--- | :--- |
| `personal-blog` | GCE e2-micro | `mysqldump` of the local `ghost` MySQL, volume `personal-blog_ghost-content`, `.env` | `s3:https://storage.googleapis.com/<BACKUP_BUCKET>/personal-blog` |
| `taiga` | runs on Cloud Run; backed up from the VM | `pg_dump -Fc` of the **Neon** `taiga` database (`postgres:15` client), mirror of `gs://$TAIGA_MEDIA_BUCKET`, volume `edge_caddy-data`, `.env` | `s3:https://storage.googleapis.com/<BACKUP_BUCKET>/taiga` |

- restic encrypts everything client-side with `RESTIC_PASSWORD`, which lives in the VM `.env` **and in your
  password manager** (the `.env` copy inside the snapshots is useless without it).
- Retention: 7 daily, 4 weekly, 6 monthly; `restic check` every Sunday.
- The newest 7 dumps also stay on the VM in `/var/backups/stacks/<stack>/` for quick restores.
- The one-off migration exports and archives (final dumps + content of the legacy GCP stack, restorable with `mysql` / `pg_restore`) are kept under
  `gs://$BACKUP_BUCKET/migration/<stack>/export-<timestamp>/` (outside the restic repositories).
- Optional: set `BACKUP_PING_URL` (e.g. healthchecks.io) in the `.env` to get alerted when a daily run is missed.

## Setup (once per VM)

1. Create an HMAC key for the VM and set `RESTIC_REPOSITORY`, `AWS_ACCESS_KEY_ID`, and `AWS_SECRET_ACCESS_KEY` in `/opt/stacks/<stack>/.env`:

   ```bash
   gcloud storage hmac create "stack-backup-writer@${GCP_PROJECT_ID}.iam.gserviceaccount.com" \
     --project "$GCP_PROJECT_ID"      # prints the access ID and the secret ONCE
   ```
2. Initialise and test:

   ```bash
   ssh deploy@<vm>
   python3 /opt/stacks/.ops/backup_stack.py --stack <stack> --init
   python3 /opt/stacks/.ops/backup_stack.py --stack <stack>
   python3 /opt/stacks/.ops/backup_stack.py --stack <stack> --restore-test
   python3 /opt/stacks/.ops/backup_stack.py --stack <stack> --snapshots
   systemctl list-timers 'stack-backup@*'
   ```

Run `--restore-test` before each cutover and then quarterly.

## Restore

### Database only, from a local dump (fastest)

```bash
cd /opt/stacks/personal-blog
docker compose stop ghost
gunzip -c /var/backups/stacks/personal-blog/personal-blog-db-<ts>.sql.gz \
  | docker compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot ghost'
docker compose up -d --wait

# Taiga's database is on Neon (no compose stack on the VM): restore with a postgres:15 client using the
# TAIGA_DB_* values from /opt/stacks/taiga/.env. Cloud Run keeps serving; requests may fail during the restore.
cd /opt/stacks/taiga && set -a && . ./.env && set +a
docker run --rm -i -e PGPASSWORD="$TAIGA_DB_PASSWORD" -e PGSSLMODE="${TAIGA_DB_SSLMODE:-require}" postgres:15.19-alpine \
  pg_restore -h "$TAIGA_DB_HOST" -p "${TAIGA_DB_PORT:-5432}" -U "$TAIGA_DB_USER" -d "$TAIGA_DB_NAME" \
  --clean --if-exists --no-owner --no-acl < /var/backups/stacks/taiga/taiga-db-<ts>.dump
# media: gcloud storage rsync <restored taiga-media dir> "gs://$TAIGA_MEDIA_BUCKET"   (from a workstation)
```

### Full restore from restic (new VM or lost disk)

For the blog, the old `.env` must be in place **before** the stack starts for the first time: MySQL stores the
passwords from the first boot inside its data volume, and the dump only matches the old credentials. Taiga's
database lives on Neon, so a new VM only needs its `.env` back for the nightly backups.

1. `terraform apply` (the reserved/static IP is kept) and `bootstrap_vm.py`.
2. On the VM, restore the newest snapshot. `RESTIC_PASSWORD` comes from your password manager; the bucket
   key can be the old one or a freshly created one:

   ```bash
   export RESTIC_REPOSITORY=... RESTIC_PASSWORD=... AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... AWS_DEFAULT_REGION=...
   docker run --rm -e RESTIC_REPOSITORY -e RESTIC_PASSWORD -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_DEFAULT_REGION \
     -v /tmp/restore:/restore restic/restic:0.19.1 restore latest --tag <stack> --target /restore
   sudo chown -R deploy:deploy /tmp/restore     # restic runs as root in the container (admin user has sudo)
   install -d -m 750 /opt/stacks/<stack>
   install -m 600 /tmp/restore/backup/env/.env /opt/stacks/<stack>/.env   # update AWS_* if you created a new key
   ```

3. From your workstation: `python3 cloud/scripts/deploy_stack.py --stack <stack> --host deploy@<ip> --skip-seed`
   (no `--init-env`). The stack starts with the old passwords and empty volumes.
4. On the VM, stop the app, copy the volumes back and restore the newest dump from `/tmp/restore/backup/dumps/`:

   ```bash
   cd /opt/stacks/<stack>
   docker compose stop ghost            # blog only; Taiga's DB restore is the Neon command above
   for vol in /tmp/restore/backup/volumes/*; do
     docker run --rm -v "$vol":/src:ro -v "$(basename "$vol")":/dst alpine:3.24.4 sh -c 'cp -a /src/. /dst/'
   done
   # then the database restore commands from the previous section, pointing at /tmp/restore/backup/dumps/<file>
   docker compose up -d --wait
   rm -rf /tmp/restore
   ```

## GPU dev machine: LiteLLM's database

Not part of restic. The GPU VM's `litellm-db-backup` container dumps LiteLLM's database (admin UI logins, virtual
keys, users, spend logs) once a day: the newest 7 stay on the VM's data disk (`/mnt/data/litellm-db/backups`), and each
one goes to personal-host's restricted `gpubackup` user (`bootstrap_vm.py --tunnel-pubkey-file`), which keeps the
newest 14 in `/var/backups/gpu-dev/litellm/` (gzip SQL, readable by the `adm` group). Restores are automatic: a replaced
VM's empty `litellm-db` loads the newest one before it accepts connections. To go back to an older dump, copy it on
personal-host to a later name so it becomes the newest, e.g.
`sudo -u gpubackup cp litellm-20261201T040000Z.sql.gz litellm-20261210T000000Z.sql.gz`, and start the VM on an empty disk.
Details: [`development/README.md`](../development/README.md) (*LiteLLM admin UI & database backups*).
