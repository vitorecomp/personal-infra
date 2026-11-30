#!/usr/bin/env bash
set -euo pipefail

export DSH_HOME="${DSH_HOME:-/dsh-home}"
export LITELLM_BASE_URL="${LITELLM_BASE_URL:-http://litellm:4000/v1}"
export LITELLM_API_KEY="${LITELLM_API_KEY:-${LITELLM_MASTER_KEY:-}}"
export OPENAI_BASE_URL="${OPENAI_BASE_URL:-$LITELLM_BASE_URL}"
export OPENAI_API_KEY="${OPENAI_API_KEY:-$LITELLM_API_KEY}"

mkdir -p "${DSH_HOME}"

# Home-level patch (applies to every profile, after each profile's own patch): the private LiteLLM gateway as the
# `litellm` route and the default model. Refreshed on every start; see the template for details.
context_window="${HARNESS_CONTEXT_WINDOW:-65536}"
[[ "$context_window" =~ ^[0-9]+$ ]] || { echo "[warn] HARNESS_CONTEXT_WINDOW='$context_window' is not a number; using 65536." >&2; context_window=65536; }
sed -e "s|__LITELLM_BASE_URL__|${LITELLM_BASE_URL}|g" -e "s|__CONTEXT_WINDOW__|${context_window}|g" \
  /etc/deepseek-harness/cordis.patch.yml.template > "${DSH_HOME}/cordis.patch.yml"

# `dsh web` binds loopback only (127.0.0.1:3081). Caddy fronts it on 0.0.0.0:3080 inside the container namespace
# (the host publishes 127.0.0.1:3080, the reverse tunnel reaches deepseek-harness:3080) and proxies HTTP + WebSocket.
#
# Login, passwordless: dsh mints a random launch token per process, accepted on `GET /?token=...`, which sets a signed
# cookie valid for 30 days (its signing secret persists in $DSH_HOME/.credentials.yaml, so restarts keep sessions).
# Caddy hands that token out itself: opening `/` without a session (dsh answers 401) redirects to the tokenized URL,
# and `/login` is an alias. The only gate is reaching this port at all: 127.0.0.1 on the GPU VM and, through the
# reverse tunnel, 127.0.0.1:3080 on personal-host, i.e. SSH access.
INTERNAL_PORT="${DSH_INTERNAL_PORT:-3081}"
PUBLIC_PORT="${DSH_PORT:-3080}"
DSH_LOG="$(mktemp /tmp/dsh-web.XXXXXX.log)"

dsh web --host 127.0.0.1 --port "${INTERNAL_PORT}" --no-open > >(tee -a "${DSH_LOG}") 2>&1 &
DSH_PID=$!
CADDY_PID=""
trap 'kill -TERM "${DSH_PID}" ${CADDY_PID:+"${CADDY_PID}"} 2>/dev/null || true' TERM INT

token=""
for _ in $(seq 1 600); do
  token="$(sed 's/\x1b\[[0-9;]*m//g' "${DSH_LOG}" | grep -oE '[?&]token=[^&[:space:]]+' | tail -n1 | cut -d= -f2- || true)"
  [[ -n "${token}" ]] && break
  if ! kill -0 "${DSH_PID}" 2>/dev/null; then
    echo "[harness] dsh web exited before printing its URL." >&2
    wait "${DSH_PID}" || exit $?
    exit 1
  fi
  sleep 1
done
[[ -n "${token}" ]] || { echo "[harness] no launch token from dsh web after 10 min." >&2; exit 1; }

CADDYFILE="$(mktemp /tmp/Caddyfile.XXXXXX)"
cat > "${CADDYFILE}" <<EOF
{
	admin off
	auto_https off
	persist_config off
}
:${PUBLIC_PORT} {
	route {
		redir /login /?token=${token} 302
		@entry {
			path /
			not query token=*
		}
		reverse_proxy @entry 127.0.0.1:${INTERNAL_PORT} {
			@no_session status 401
			handle_response @no_session {
				redir * /?token=${token} 302
			}
		}
		reverse_proxy 127.0.0.1:${INTERNAL_PORT}
	}
}
EOF
chmod 0600 "${CADDYFILE}"

caddy run --config "${CADDYFILE}" --adapter caddyfile &
CADDY_PID=$!

# Either process exiting ends the container; the restart policy brings both back (with a fresh launch token).
set +e
wait -n "${DSH_PID}" "${CADDY_PID}"
rc=$?
kill -TERM "${DSH_PID}" "${CADDY_PID}" 2>/dev/null
wait 2>/dev/null
exit "${rc}"
