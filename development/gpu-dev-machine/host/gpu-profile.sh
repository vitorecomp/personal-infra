#!/usr/bin/env bash
# gpu-profile: applies the deployment profile requested by the switcher UI (installed by deploy_gpu_stack.sh as
# /usr/local/bin/gpu-profile; run as root by gpu-profile-apply.service when gpu-profile.path sees a new request).
#
#   gpu-profile apply     apply $PROFILE_DIR/request (JSON {"profile", "id"}), writing status.json as it goes
#   gpu-profile status    print status.json
#
# Profiles live in the stack's profiles.json (version-controlled, shipped by the pipeline); a request can only name
# one of them. The choice is persisted in $PROFILE_DIR/active and in gs://<cache-bucket>/gpu-profile/active, so the
# boot hook's resume and later pipeline deploys keep it. Every apply holds the stack lock that deploy_gpu_stack.sh
# takes, so it never overlaps a pipeline deploy or the boot hook.
#   * vLLM's memory share changes (DeepSeek only <-> a profile with an image model): the deploy script re-runs in
#     resume mode, which writes the new share into .env and recreates the stack (vLLM reloads, ~1-5 min warm).
#   * Only the image model changes: just the image-server container restarts; vLLM keeps serving.
set -uo pipefail

DATA_ROOT="${DATA_ROOT:-/mnt/data}"
PROFILE_DIR="${PROFILE_DIR:-$DATA_ROOT/gpu-profile}"
STACK_DIR="${STACK_DIR:-$DATA_ROOT/stacks/gpu-dev-machine}"
PROFILES="$STACK_DIR/profiles.json"
LOCK="$PROFILE_DIR/.lock"
LOG="$PROFILE_DIR/apply.log"
IMAGE_READY_TIMEOUT_SEC="${IMAGE_READY_TIMEOUT_SEC:-3600}"   # first use downloads the model (tens of GB)

status() {  # STATE PROFILE MESSAGE [finished]
  python3 - "$PROFILE_DIR/status.json" "$1" "$2" "$3" "${4:-}" "${REQ_ID:-}" "$LOG" "${STARTED:-}" <<'PY'
import json, os, sys, time
path, state, profile, message, finished, req_id, log, started = sys.argv[1:9]
now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
try:
    tail = open(log, encoding="utf-8", errors="replace").read().splitlines()[-40:]
except OSError:
    tail = []
st = {"state": state, "profile": profile, "message": message, "request_id": req_id,
      "started": started or now, "updated": now, "log": tail}
if finished:
    st["finished"] = now
tmp = path + ".tmp"
with open(tmp, "w") as fh:
    json.dump(st, fh)
os.chmod(tmp, 0o644)
os.replace(tmp, path)
PY
}

log() { echo "[gpu-profile] $*" | tee -a "$LOG"; }

profile_field() {  # PROFILE FIELD -> value ("" when absent); FIELD: exists | util | image | min_gpus
  python3 - "$PROFILES" "$1" "$2" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1])); p = cfg["profiles"].get(sys.argv[2]); f = sys.argv[3]
if p is None:
    sys.exit(0)
print({"exists": "yes", "util": p["vllm_gpu_memory_utilization"], "image": (p.get("image") or {}).get("name", ""),
       "min_gpus": p.get("min_gpus", 1)}[f])
PY
}

gcs_push_active() {
  local bucket=""
  [[ -r /etc/gpu-cache-bucket ]] && bucket="$(. /etc/gpu-cache-bucket; echo "${CACHE_BUCKET:-}")"
  [[ -n "$bucket" ]] || return 0
  # gcloud output names the bucket (it embeds the project ID): keep it out of the shipped journal.
  timeout 120 gcloud storage cp "$PROFILE_DIR/active" "gs://$bucket/gpu-profile/active" >/dev/null 2>&1 \
    && log "Saved the choice to the GCS cache (survives VM replacement)." \
    || log "[warn] Could not save the choice to the GCS cache (the 15-min gpu-gcs-sync will retry)."
}

wait_image_ready() {  # waits for image-server /health through the container network
  local waited=0
  while (( waited < IMAGE_READY_TIMEOUT_SEC )); do
    if podman exec image-server bash /etc/gpu-profiles/image-health.sh >/dev/null 9>&- 2>&1; then
      return 0
    fi
    if [[ "$(podman inspect -f '{{.State.Status}}' image-server 2>/dev/null)" != "running" ]]; then
      log "[error] image-server stopped while loading; last lines:"
      podman logs --tail 15 image-server 2>&1 | tr '\r' '\n' | grep -v '^\s*$' | tail -15 | cut -c1-220 | tee -a "$LOG"
      return 1
    fi
    (( waited % 120 == 0 )) && log "image-server still loading ($((waited / 60)) min): $(podman logs --tail 1 image-server 2>&1 | tr '\r' '\n' | tail -1 | cut -c1-140)"
    sleep 15; waited=$((waited + 15))
  done
  log "[error] image-server did not become ready within ${IMAGE_READY_TIMEOUT_SEC}s."
  return 1
}

# Container monitors (conmon) never take the stack lock; one that holds it inherited the descriptor from a process
# that started the container while holding it (2026-11-30: `podman restart` from gpu-profile kept the lock held by
# image-server's conmon until the container stopped). Restarting that container releases it.
release_stale_lock_holders() {  # LOCKFILE
  local fd pid comm cid
  # Holders can exit between the scan and the lookups (restarting one container ends its other descriptors too):
  # every lookup tolerates a vanished process, also under `set -e` / pipefail in deploy_gpu_stack.sh.
  for fd in $(sudo find /proc/[0-9]*/fd -lname "$1" 2>/dev/null || true); do
    pid="$(cut -d/ -f3 <<<"$fd")"
    comm="$(sudo cat "/proc/$pid/comm" 2>/dev/null || true)"
    [[ "$comm" == conmon ]] || continue
    cid="$( { sudo cat "/proc/$pid/cmdline" 2>/dev/null || true; } | tr '\0' '\n' | sed -n '/^-c$/{n;p;q}')" || cid=""
    [[ -n "$cid" ]] || continue
    log "The stack lock is held by the monitor of container $(sudo podman inspect -f '{{.Name}}' "$cid" 2>/dev/null || echo "${cid:0:12}") (an inherited descriptor): restarting it to release the lock."
    sudo timeout 120 podman restart --time 30 "$cid" >/dev/null 2>&1 || true
  done
}

# Every command below that may start or touch containers runs with fd 9 (the stack lock) closed: Podman passes
# inherited descriptors on to conmon, which would hold the lock for as long as the container lives.
# "running" means usable through the gateway: one small image through LiteLLM's `image` route (the model loaded
# can be up while LiteLLM still resolves image-server to its previous address for a few seconds).
litellm_image_ok() {
  local key
  key="$(sed -n 's/^LITELLM_MASTER_KEY=//p' "$STACK_DIR/.env" | head -n1)"
  printf 'Authorization: Bearer %s\n' "$key" | curl -s --max-time 300 -H @- -H 'Content-Type: application/json' \
    http://127.0.0.1:4000/v1/images/generations -d '{"model": "image", "prompt": "a small red cube", "n": 1, "size": "256x256"}' 9>&- \
    | python3 -c 'import json, sys; d = json.load(sys.stdin); sys.exit(0 if (d.get("data") or [{}])[0].get("b64_json") else 1)' 2>/dev/null
}

apply() {
  mkdir -p "$PROFILE_DIR"
  local req profile
  req="$(cat "$PROFILE_DIR/request" 2>/dev/null)" || { echo "[gpu-profile] No request."; return 0; }
  profile="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("profile",""))' "$req" 2>/dev/null)"
  REQ_ID="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("id",""))' "$req" 2>/dev/null)"
  local last_id
  last_id="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("request_id",""))' "$PROFILE_DIR/status.json" 2>/dev/null)"
  if [[ -n "$REQ_ID" && "$REQ_ID" == "$last_id" ]]; then
    return 0   # already handled (the path unit can fire more than once for one request)
  fi
  STARTED="$(date -u +%FT%TZ)"
  : > "$LOG"
  if [[ -z "$profile" || "$(profile_field "$profile" exists)" != "yes" ]]; then
    log "[error] Unknown profile '$profile' (not in $PROFILES)."
    status failed "$profile" "unknown profile" finished; return 1
  fi
  status queued "$profile" "waiting for the stack lock (a deploy or boot-hook resume may be running)"
  exec 9>>"$LOCK"
  local lock_waited=0
  until flock -n 9; do
    release_stale_lock_holders "$LOCK"
    if (( lock_waited >= 10800 )); then
      log "[error] The stack stayed locked for 3 h; giving up."
      status failed "$profile" "stack lock timeout" finished; return 1
    fi
    sleep 10; lock_waited=$((lock_waited + 10))
  done
  status applying "$profile" "applying"

  local gpus min_gpus new_util cur_util image
  gpus="$(nvidia-smi -L 2>/dev/null | grep -c '^GPU ' || true)"
  min_gpus="$(profile_field "$profile" min_gpus)"
  if (( ${gpus:-0} < min_gpus )); then
    log "[error] '$profile' needs $min_gpus GPUs; this VM has ${gpus:-0} (deploy.sh --gpus=8)."
    status failed "$profile" "needs $min_gpus GPUs" finished; return 1
  fi
  new_util="$(profile_field "$profile" util)"
  image="$(profile_field "$profile" image)"
  cur_util="$(sed -nE 's/^VLLM_GPU_MEMORY_UTILIZATION=(.*)$/\1/p' "$STACK_DIR/.env" | tail -n1)"
  log "Switching to '$profile' (vLLM memory share ${cur_util:-?} -> $new_util; image model: ${image:-none})."
  echo "$profile" > "$PROFILE_DIR/active"
  gcs_push_active

  if [[ "$new_util" != "$cur_util" ]]; then
    log "vLLM's memory share changes: re-running the stack deploy in resume mode (vLLM reloads; ~1-5 min warm)."
    if GPU_STACK_LOCK_HELD=1 bash "$STACK_DIR/.deploy/deploy_gpu_stack.sh" --resume --stack-dir="$STACK_DIR" 9>&- 2>&1 \
        | sed -E 's#gs://[^/[:space:]]+#gs://<cache-bucket>#g' | tee -a "$LOG"; then
      status ok "$profile" "running" finished; return 0
    fi
    status failed "$profile" "stack deploy failed (see log)" finished; return 1
  fi

  # Same vLLM share: only the image model changes. The entrypoint reads $PROFILE_DIR/effective at start.
  echo "$profile" > "$PROFILE_DIR/effective"
  log "Restarting image-server only (vLLM keeps serving)."
  if ! out="$(podman restart --time 30 image-server 9>&- 2>&1)"; then
    log "[warn] podman restart image-server failed: ${out:0:300}"
    if ! out="$(podman start image-server 9>&- 2>&1)"; then
      # Podman can lose track of a container whose conmon was killed: recreate it from compose (its config never
      # changes with the profile, so the container matches the rest of the stack).
      log "[warn] podman start image-server failed too (${out:0:200}); recreating the container from compose."
      podman rm -f image-server >/dev/null 9>&- 2>&1 || true
      (cd "$STACK_DIR" && TMPDIR="$DATA_ROOT/containers/tmp" podman-compose -f compose.yml up -d image-server 9>&- 2>&1 | tail -n 3 | tee -a "$LOG")
    fi
  fi
  # Same fingerprint deploy_gpu_stack.sh keeps, so the next pipeline deploy does not restart image-server again.
  (cd "$STACK_DIR" && cat profiles.json image-server/entrypoint.sh image-server/health.sh "$PROFILE_DIR/effective" 2>/dev/null \
    | sha256sum | cut -c1-16) > "$PROFILE_DIR/.image-spec"
  if [[ -z "$image" ]]; then
    status ok "$profile" "running (no image model)" finished; return 0
  fi
  if wait_image_ready; then
    local tries
    for tries in $(seq 1 18); do
      if litellm_image_ok; then
        log "[ok] image-server serves '$image' (test image through LiteLLM)."
        status ok "$profile" "running" finished; return 0
      fi
      sleep 10
    done
    log "[error] image-server is up but no image came back through LiteLLM within 3 min."
    status failed "$profile" "image model up, not reachable through LiteLLM" finished; return 1
  fi
  status failed "$profile" "image-server not ready (see log)" finished; return 1
}

case "${1:-}" in
  apply) apply ;;
  status) cat "$PROFILE_DIR/status.json" 2>/dev/null || echo '{"state":"unknown"}' ;;
  *) echo "Usage: gpu-profile apply|status" >&2; exit 2 ;;
esac
