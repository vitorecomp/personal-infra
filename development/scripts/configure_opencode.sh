#!/usr/bin/env bash
# Idempotently points a local OpenCode at the private LiteLLM gateway of the GPU dev machine.
#
# The gateway (development/gpu-dev-machine: LiteLLM in front of vLLM) is reachable from this workstation only through
# an SSH port forward to personal-host:
#     ssh -N -L 4000:127.0.0.1:4000 -L 3080:127.0.0.1:3080 ubuntu@<personal-host>
#
# Merges into the existing OpenCode config (every other setting is kept):
#   * one OpenAI-compatible provider (default id `litellm`) with the gateway's model and its real limits: the context
#     window is read from the gateway (vLLM's max_model_len follows the GPU count: 262144 on 8 GPUs, 65536 on 4), so
#     re-run this after switching `deploy.sh --gpus`; the output cap stays at 8192;
#   * that model as OpenCode's default (`--no-default-model` leaves the current default alone);
#   * the API key never enters the config: it is copied from development/.env (LITELLM_MASTER_KEY) to a mode-0600 key
#     file the config references as `{file:...}` (`--key-source env` uses `{env:LITELLM_MASTER_KEY}` instead).
# `--dry-run` prints the changes; `--check` also asks the gateway for its models and one tool call (OpenCode relies on
# tool calling). Writes are atomic and only happen when something changed. Refuses JSON-with-comments configs.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEV_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
CONFIG="${OPENCODE_CONFIG:-$CONFIG_HOME/opencode/opencode.json}"
DOTENV="$DEV_ROOT/.env"
BASE_URL="${LITELLM_BASE_URL:-http://127.0.0.1:4000/v1}"
PROVIDER_ID="litellm"
PROVIDER_NAME="Private DeepSeek (LiteLLM)"
MODEL_ID="deepseek-v4.1-flash"
MODEL_NAME="DeepSeek V4.1 Flash (private)"
CONTEXT=auto
CONTEXT_FALLBACK=65536
OUTPUT=8192
KEY_SOURCE="file"
KEY_FILE=""
SET_DEFAULT=true
CHECK=false
DRY_RUN=false
KEY_VAR="LITELLM_MASTER_KEY"

usage() {
  cat <<EOF
Usage: ./development/scripts/configure_opencode.sh [options]

Points the local OpenCode at the GPU dev machine's private LiteLLM gateway (through the ssh -L forward).

Options:
  --config=PATH          OpenCode config (default: \$OPENCODE_CONFIG or $CONFIG_HOME/opencode/opencode.json)
  --dotenv=PATH          Where $KEY_VAR lives (default: development/.env)
  --base-url=URL         Gateway URL through the forward (default: $BASE_URL)
  --provider-id=ID       Provider id in the OpenCode config (default: $PROVIDER_ID)
  --provider-name=NAME   Provider display name
  --model-id=ID          Model id served by LiteLLM (default: $MODEL_ID)
  --model-name=NAME      Model display name
  --context=N|auto       Context window; auto (default) reads vLLM's max_model_len through the gateway, falling
                         back to $CONTEXT_FALLBACK when it is unreachable
  --output=N             Output token cap (default: $OUTPUT)
  --key-source=file|env  file: copy $KEY_VAR to a 0600 key file referenced as {file:...} (default);
                         env: reference {env:$KEY_VAR} (export it before starting opencode)
  --key-file=PATH        Key file (default: $CONFIG_HOME/opencode/secrets/<provider-id>.key)
  --no-default-model     Do not make this model OpenCode's default
  --check                Also check the gateway: its models, then one tool call
  --dry-run              Show what would change without writing anything
  -h, --help             Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config=*) CONFIG="${1#*=}" ;;
    --dotenv=*) DOTENV="${1#*=}" ;;
    --base-url=*) BASE_URL="${1#*=}" ;;
    --provider-id=*) PROVIDER_ID="${1#*=}" ;;
    --provider-name=*) PROVIDER_NAME="${1#*=}" ;;
    --model-id=*) MODEL_ID="${1#*=}" ;;
    --model-name=*) MODEL_NAME="${1#*=}" ;;
    --context=*) CONTEXT="${1#*=}" ;;
    --output=*) OUTPUT="${1#*=}" ;;
    --key-source=*) KEY_SOURCE="${1#*=}" ;;
    --key-file=*) KEY_FILE="${1#*=}" ;;
    --no-default-model) SET_DEFAULT=false ;;
    --check) CHECK=true ;;
    --dry-run) DRY_RUN=true ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[error] Unknown argument: $1" >&2; usage >&2; exit 1 ;;
  esac
  shift
done

[[ "$KEY_SOURCE" == "file" || "$KEY_SOURCE" == "env" ]] || { echo "[error] --key-source must be file or env." >&2; exit 1; }
[[ ( "$CONTEXT" == auto || "$CONTEXT" =~ ^[0-9]+$ ) && "$OUTPUT" =~ ^[0-9]+$ ]] || { echo "[error] --context must be an integer or auto, --output an integer." >&2; exit 1; }
KEY_FILE="${KEY_FILE:-$CONFIG_HOME/opencode/secrets/$PROVIDER_ID.key}"
KEY_FILE="${KEY_FILE/#\~/$HOME}"
CONFIG="${CONFIG/#\~/$HOME}"

dotenv_get() {  # KEY -> value from DOTENV (quotes stripped), empty if absent
  [[ -f "$DOTENV" ]] || return 0
  sed -nE "s/^(export[[:space:]]+)?$1=(.*)$/\2/p" "$DOTENV" | head -n1 | sed -E "s/^([\"'])(.*)\1\$/\2/"
}

KEY="${!KEY_VAR:-}"
[[ -n "$KEY" ]] || KEY="$(dotenv_get "$KEY_VAR")"
if [[ "$KEY_SOURCE" == "file" ]] || $CHECK; then
  if [[ -z "$KEY" || "$KEY" == "__generate__" ]]; then
    echo "[error] $KEY_VAR not found in the environment or $DOTENV (run development/scripts/setup.sh first)." >&2
    exit 1
  fi
fi
PREFIX="[ok] Updated"; $DRY_RUN && PREFIX="[dry-run] Would update"
auth() { printf 'Authorization: Bearer %s\n' "$KEY"; }  # header via stdin: the key never appears in argv

# --- Context window: vLLM rejects an impossible output budget, before generating anything, with
#     "max_tokens=... cannot be greater than max_model_len=N"; that N is the context window. ---------------------------
if [[ "$CONTEXT" == auto ]]; then
  detected=""
  if [[ -n "$KEY" && "$KEY" != "__generate__" ]]; then
    probe='{"model":"'"$MODEL_ID"'","max_tokens":100000000,"messages":[{"role":"user","content":"hi"}]}'
    detected="$(auth | curl -s --max-time 20 -H @- -H 'Content-Type: application/json' -d "$probe" "${BASE_URL%/}/chat/completions" 2>/dev/null \
      | grep -oE 'max_model_len=[0-9]+|maximum context length is [0-9]+' | grep -oE '[0-9]+$' | head -n1 || true)"
  fi
  if [[ -n "$detected" ]]; then
    CONTEXT="$detected"
    echo "[ok] The gateway serves a ${CONTEXT}-token context window (vLLM max_model_len)."
  else
    # Keep what an earlier run configured (a run without the forward must not shrink a correct 262144 to the fallback).
    configured="$(python3 -c 'import json, sys
try:
    c = json.load(open(sys.argv[1], encoding="utf-8"))
    print(int(c["provider"][sys.argv[2]]["models"][sys.argv[3]]["limit"]["context"]))
except Exception:
    pass' "$CONFIG" "$PROVIDER_ID" "$MODEL_ID" 2>/dev/null || true)"
    CONTEXT="${configured:-$CONTEXT_FALLBACK}"
    echo "[warn] Could not read the context window from the gateway at $BASE_URL (SSH forward down, VM off, or no key);"
    echo "       using $CONTEXT ($([[ -n "$configured" ]] && echo "already configured" || echo "default")); pass --context=N, or re-run with the forward up."
  fi
fi

# --- Key file (mode 0600 in a 0700 directory; the key itself is never printed) ------------------------------------
if [[ "$KEY_SOURCE" == "file" ]]; then
  API_KEY_REF="{file:$KEY_FILE}"
  if [[ -f "$KEY_FILE" ]] && [[ "$(cat "$KEY_FILE")" == "$KEY" ]]; then
    echo "[ok] Key file $KEY_FILE already current."
  elif $DRY_RUN; then
    echo "$PREFIX key file $KEY_FILE (mode 0600; the key itself is never printed)."
  else
    mkdir -p "$(dirname "$KEY_FILE")"
    chmod 0700 "$(dirname "$KEY_FILE")"
    tmp="$(umask 077; mktemp "$(dirname "$KEY_FILE")/.key.XXXXXX")"
    printf '%s\n' "$KEY" > "$tmp"
    chmod 0600 "$tmp"
    mv -f "$tmp" "$KEY_FILE"
    echo "$PREFIX key file $KEY_FILE (mode 0600; the key itself is never printed)."
  fi
else
  API_KEY_REF="{env:$KEY_VAR}"
fi

# --- Merge the provider into the OpenCode config (bash cannot edit JSON safely; same embedded-Python pattern as
#     deploy.sh). Exit status: 0 changed/would change, 3 already current, 1 error. ------------------------------------
set +e
OC_CONFIG="$CONFIG" OC_DRY_RUN="$DRY_RUN" OC_PROVIDER_ID="$PROVIDER_ID" OC_PROVIDER_NAME="$PROVIDER_NAME" \
OC_BASE_URL="$BASE_URL" OC_API_KEY_REF="$API_KEY_REF" OC_MODEL_ID="$MODEL_ID" OC_MODEL_NAME="$MODEL_NAME" \
OC_CONTEXT="$CONTEXT" OC_OUTPUT="$OUTPUT" OC_SET_DEFAULT="$SET_DEFAULT" python3 - <<'PY'
import json, os, sys, tempfile
e = os.environ
path = e["OC_CONFIG"]
if os.path.exists(path):
    try:
        with open(path, encoding="utf-8") as fh:
            config = json.load(fh)
    except json.JSONDecodeError as err:
        sys.exit(f"[error] {path} is not plain JSON ({err}); edit it by hand or pass --config to another file.")
    if not isinstance(config, dict):
        sys.exit(f"[error] {path} does not contain a JSON object.")
else:
    config = {"$schema": "https://opencode.ai/config.json"}
desired = dict(config)
desired.setdefault("$schema", "https://opencode.ai/config.json")
desired["provider"] = {**(config.get("provider") or {}), e["OC_PROVIDER_ID"]: {
    "npm": "@ai-sdk/openai-compatible",
    "name": e["OC_PROVIDER_NAME"],
    "options": {"baseURL": e["OC_BASE_URL"], "apiKey": e["OC_API_KEY_REF"]},
    "models": {e["OC_MODEL_ID"]: {"name": e["OC_MODEL_NAME"],
                                  "limit": {"context": int(e["OC_CONTEXT"]), "output": int(e["OC_OUTPUT"])}}},
}}
if e["OC_SET_DEFAULT"] == "true":
    desired["model"] = f'{e["OC_PROVIDER_ID"]}/{e["OC_MODEL_ID"]}'
rendered = json.dumps(desired, indent=2) + "\n"
if os.path.exists(path) and open(path, encoding="utf-8").read() == rendered:
    sys.exit(3)
if e["OC_DRY_RUN"] != "true":
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    mode = os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o644
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".opencode.json.")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(rendered)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
PY
rc=$?
set -e
case "$rc" in
  0) echo "$PREFIX $CONFIG: provider '$PROVIDER_ID' -> $BASE_URL, model $MODEL_ID (context $CONTEXT, output $OUTPUT)$($SET_DEFAULT && echo ", default model $PROVIDER_ID/$MODEL_ID")." ;;
  3) echo "[ok] $CONFIG already points OpenCode at $BASE_URL." ;;
  *) exit 1 ;;
esac
[[ "$KEY_SOURCE" == "env" ]] && echo "[info] Export $KEY_VAR before starting opencode (it is read from the environment)."

# --- Optional gateway check: models, then one tool call ------------------------------------------------------------
if $CHECK; then
  base="${BASE_URL%/}"
  models="$(auth | curl -s --max-time 15 -H @- "$base/models" 2>/dev/null || true)"
  if [[ -z "$models" ]]; then
    echo "[error] Gateway unreachable at $base. Start the SSH forward first:"
    echo "        ssh -N -L 4000:127.0.0.1:4000 -L 3080:127.0.0.1:3080 ubuntu@$(dotenv_get TUNNEL_SSH_HOST || true)"
    echo "        (or the GPU VM is down: a preempted VM takes about an hour to resume the stack)"
    exit 1
  fi
  if ! grep -q "\"$MODEL_ID\"" <<<"$models"; then
    echo "[error] The gateway does not list $MODEL_ID: ${models:0:300}"
    exit 1
  fi
  echo "[ok] Gateway answers; it serves $MODEL_ID."
  echo "[check] Asking for one tool call (the model reasons first; up to a few minutes)..."
  body='{"model":"'"$MODEL_ID"'","max_tokens":1024,"tool_choice":"auto","messages":[{"role":"user","content":"Read the file README.md using the tool."}],"tools":[{"type":"function","function":{"name":"read_file","description":"Read a file from the workspace","parameters":{"type":"object","properties":{"path":{"type":"string"}},"required":["path"]}}}]}'
  reply="$(auth | curl -s --max-time 600 -H @- -H 'Content-Type: application/json' -d "$body" "$base/chat/completions" 2>/dev/null || true)"
  call="$(python3 -c 'import json, sys
try:
    m = json.load(sys.stdin)["choices"][0]["message"]
    f = (m.get("tool_calls") or [])[0]["function"]
    print(f["name"] + "(" + f["arguments"] + ")")
except Exception:
    pass' <<<"$reply")"
  if [[ -n "$call" ]]; then
    echo "[ok] Tool calling works: $call."
  else
    echo "[error] No tool call came back: ${reply:0:300}"
    exit 1
  fi
fi
echo "[next] Keep the SSH forward running, then start \`opencode\` (model: $PROVIDER_ID/$MODEL_ID)."
