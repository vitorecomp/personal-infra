# LiteLLM's database (admin UI logins, virtual keys, users, spend logs) and its daily backup job, one image for both
# compose services: `litellm-db` (postgres; on an empty data dir it first loads the newest backup from the backup host)
# and `litellm-db-backup` (pg_dump once a day to /backups and the backup host). See development/README.md.
FROM docker.io/library/postgres:17.12-alpine

RUN apk add --no-cache openssh-client-default

COPY backup-host.sh /usr/local/lib/litellm-db/backup-host.sh
COPY entrypoint.sh /usr/local/bin/litellm-db-entrypoint
COPY restore-from-backup-host.sh /docker-entrypoint-initdb.d/10-restore-from-backup-host.sh
COPY backup.sh /usr/local/bin/litellm-db-backup
COPY set-password.sh /usr/local/bin/litellm-db-set-password
RUN chmod 0755 /usr/local/bin/litellm-db-entrypoint /usr/local/bin/litellm-db-backup /usr/local/bin/litellm-db-set-password \
      /docker-entrypoint-initdb.d/10-restore-from-backup-host.sh

ENTRYPOINT ["/usr/local/bin/litellm-db-entrypoint"]
CMD ["postgres"]
