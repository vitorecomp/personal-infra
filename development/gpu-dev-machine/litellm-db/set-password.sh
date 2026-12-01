#!/bin/sh
# Run by deploy_gpu_stack.sh after every start (`podman exec litellm-db litellm-db-set-password`): sets the role's
# password to POSTGRES_PASSWORD (derived from LITELLM_MASTER_KEY), which the postgres image applies only when it
# initializes an empty data dir. Without it, a rotated master key would lock LiteLLM out of its database.
# Unix socket: trusted inside the container, so no password is needed to change it.
set -eu
printf '%s\n' "ALTER ROLE CURRENT_USER PASSWORD :'pw';" \
  | psql -v ON_ERROR_STOP=1 --no-psqlrc --quiet -v pw="$POSTGRES_PASSWORD" --username "$POSTGRES_USER" --dbname "$POSTGRES_DB"
