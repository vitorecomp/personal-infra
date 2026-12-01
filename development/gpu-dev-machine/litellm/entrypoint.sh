#!/bin/sh
# Waits until litellm-db accepts TCP connections, then starts the proxy. On a fresh disk the database's first start
# restores the newest backup from the backup host before it listens on TCP; LiteLLM would exit on the unreachable
# database and restart-loop meanwhile. After LITELLM_DB_WAIT_SEC it starts anyway (and LiteLLM's own retries decide).
set -eu
python3 - <<'PY'
import os
import socket
import time
import urllib.parse

url = urllib.parse.urlsplit(os.environ.get("DATABASE_URL", ""))
if url.hostname:
    deadline = time.monotonic() + int(os.environ.get("LITELLM_DB_WAIT_SEC", "900"))
    waited = False
    while True:
        try:
            socket.create_connection((url.hostname, url.port or 5432), timeout=5).close()
            break
        except OSError:
            if time.monotonic() > deadline:
                print("[litellm] The database is still not reachable; starting anyway.", flush=True)
                break
            if not waited:
                print("[litellm] Waiting for the database (litellm-db)...", flush=True)
                waited = True
            time.sleep(3)
PY
exec litellm --config /app/config.yaml --host 0.0.0.0 --port 4000 "$@"
