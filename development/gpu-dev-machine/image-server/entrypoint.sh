#!/usr/bin/env bash
# image-server entrypoint: serves the image model of the active deployment profile with vllm-omni, or idles.
# The profile is read here, at container start (PROFILE_FILE, written by deploy_gpu_stack.sh / gpu-profile), not
# through compose interpolation: switching between image models then restarts only this container.
set -euo pipefail

PROFILES=/etc/gpu-profiles/profiles.json
PORT="${IMAGE_SERVER_PORT:-8091}"
profile="$(cat "${PROFILE_FILE:-/profile/effective}" 2>/dev/null || true)"
spec="$(python3 - "$PROFILES" "$profile" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
pid = sys.argv[2] if sys.argv[2] in cfg["profiles"] else cfg["default"]
img = cfg["profiles"][pid].get("image")
if img:
    print(json.dumps({"profile": pid, **img}))
PY
)"

rm -f /tmp/image-idle
if [[ -z "$spec" ]]; then
  echo "[image-server] Profile '${profile:-default}' has no image model: idling (the GPUs are left to vLLM)."
  touch /tmp/image-idle
  exec sleep infinity
fi

model="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["model"])' "$spec")"
name="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["name"])' "$spec")"
mapfile -t args < <(python3 -c 'import json,sys; print("\n".join(json.loads(sys.argv[1]).get("args", [])))' "$spec")

# vLLM must reserve its memory share before this process takes the rest; vLLM refuses to start otherwise.
echo "[image-server] Waiting for vllm-server to be healthy before loading ${model}..."
until python3 -c "import sys, urllib.request; urllib.request.urlopen(sys.argv[1], timeout=5)" "${VLLM_HEALTH_URL:-http://vllm-server:8000/health}" 2>/dev/null; do
  sleep 15
done
# vllm-omni's image endpoints accept only the first served name, "auto" or no model: LiteLLM's per-model route sends
# this name (so asking for a model that is not loaded fails with "Model mismatch"), its `image` alias sends "auto".
echo "[image-server] Serving ${model} as '${name}' on :${PORT} (vllm-omni args: ${args[*]:-none})."
exec vllm serve "$model" --omni --host 0.0.0.0 --port "$PORT" --served-model-name "$name" --dtype bfloat16 --enforce-eager "${args[@]}"
