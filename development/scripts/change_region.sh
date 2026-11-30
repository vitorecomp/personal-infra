#!/usr/bin/env bash
# Moves the GCP GPU dev machine (Regional MIG + its regional GCS cache bucket) to another region, keeping the cache.
#
# Why not just `deploy.sh --region=<new>`? deploy.sh pins an existing MIG to the region in its Terraform state (moving
# needs --force-move), and the cache bucket is region-bound (name `<project>-<prefix>-cache-<region>`, location =
# region): Terraform would try to replace the non-empty bucket, fail on `force_destroy = false`, and, by dependency
# order, after destroying the old MIG, leaving no VM at all. This script instead:
#   1. preflight: current region/bucket from the Terraform state, the machine type's zones in the target region, the
#      target region's GPU quotas;
#   2. hands the old bucket over: `terraform state rm` (the bucket and its data are KEPT, just no longer managed);
#   3. creates the new bucket (+ its IAM binding) with a targeted apply, importing it if it already exists (moving back);
#   4. copies the cache old -> new: model weights, JIT caches, harness workspace, stack files, tunnel key, and the boot
#      hook + its snapshot LAST (re-armed), but NOT the old runner credentials (the new VM registers fresh);
#   5. destroys the region-bound compute/network resources (MIG, template, custom-VPC subnet, router, NAT) in the old
#      region: otherwise Terraform creates their replacements first (create_before_destroy propagates from the
#      template) and the new subnet's CIDR conflicts with the old one;
#   6. moves the MIG with `deploy.sh --force-move --region=<new>` (extra deploy.sh flags after `--`);
#   7. records REGION in the env file. The new VM finds everything in place and resumes the stack by itself.
# Re-runnable: an interrupted move is resumed (the old region comes from the MIG/subnet in state; a bucket already
# handed over is detected and only the idempotent copy is repeated).
# The old bucket is never deleted here; the command to delete it is printed at the end.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEV_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$DEV_ROOT/.." && pwd)"
INFRA_DIR="$DEV_ROOT/infra/gcp"
ENV_FILE="$DEV_ROOT/.env"
FROM_REGION_ARG=""
TO_REGION=""
ZONES=""
PROJECT="${PROJECT_ID:-}"
NAME_PREFIX="${NAME_PREFIX:-}"
DRY_RUN=false
ASSUME_YES=false
DO_COPY=true
TRIGGER_DEPLOY=false
DEPLOY_ARGS=()

usage() {
  cat <<'EOF'
Usage: ./development/scripts/change_region.sh --to=REGION [options] [-- <extra deploy.sh flags>]

Moves the GPU dev machine's Regional MIG and its regional GCS cache bucket to REGION, copying the cache
(model weights, JIT caches, harness workspace, stack + boot hook) so the new VM resumes the stack by itself.

Options:
  --to=REGION         Target region (required), e.g. europe-west4
  --from=REGION       Source cache region override (default: auto-discovered from Terraform state or GCS)
  --zones=Z1,Z2       Target zones (default: every zone of REGION offering the machine type)
  --project=ID        GCP project (default: PROJECT_ID env, development/.env, or the active gcloud project)
  --env-file=PATH     deploy.sh env file (default: development/.env); REGION is recorded there afterwards
  --name-prefix=P     Resource prefix if not the default dev-gpu (also passed to deploy.sh)
  --no-copy           Do not copy the cache (the new region starts empty: the pipeline downloads the model again)
  --trigger-deploy    Also dispatch deploy-gpu-machine.yml afterwards (approval in the `gpu` environment applies)
  --yes               Do not ask for confirmation
  --dry-run           Print the plan and the commands without changing anything
  -h, --help          Show this help

Everything after `--` goes to deploy.sh unchanged, e.g. `-- --no-spot` or `-- --machine-type=g4-standard-96`.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --from=*) FROM_REGION_ARG="${1#*=}"; shift ;;
    --from) FROM_REGION_ARG="${2:-}"; shift 2 ;;
    --to=*) TO_REGION="${1#*=}"; shift ;;
    --to) TO_REGION="${2:-}"; shift 2 ;;
    --zones=*) ZONES="${1#*=}"; shift ;;
    --project=*) PROJECT="${1#*=}"; shift ;;
    --env-file=*) ENV_FILE="${1#*=}"; shift ;;
    --name-prefix=*) NAME_PREFIX="${1#*=}"; shift ;;
    --no-copy) DO_COPY=false; shift ;;
    --trigger-deploy) TRIGGER_DEPLOY=true; shift ;;
    --yes) ASSUME_YES=true; shift ;;
    --dry-run) DRY_RUN=true; shift ;;
    -h|--help) usage; exit 0 ;;
    --) shift; DEPLOY_ARGS=("$@"); break ;;
    *) echo "[error] Unknown argument: $1 (deploy.sh flags go after --)" >&2; usage >&2; exit 1 ;;
  esac
done

[[ "$TO_REGION" =~ ^[a-z]+-[a-z]+[0-9]+$ ]] || { echo "[error] --to=REGION is required (e.g. europe-west4)." >&2; exit 1; }
if [[ -n "$FROM_REGION_ARG" ]]; then
  [[ "$FROM_REGION_ARG" =~ ^[a-z]+-[a-z]+[0-9]+$ ]] || { echo "[error] Invalid --from=REGION: '$FROM_REGION_ARG' (e.g. europe-west2)." >&2; exit 1; }
fi
if [[ -n "$ZONES" ]]; then
  for z in ${ZONES//,/ }; do
    [[ "${z%-*}" == "$TO_REGION" ]] || { echo "[error] Zone $z is not in $TO_REGION." >&2; exit 1; }
  done
fi

dotenv_get() {  # KEY -> value from the env file (quotes stripped), empty if absent
  [[ -f "$ENV_FILE" ]] || return 0
  python3 - "$ENV_FILE" "$1" <<'PY'
import sys
path, key = sys.argv[1], sys.argv[2]
for raw in open(path, encoding="utf-8"):
    line = raw.strip()
    if line.startswith("export "):
        line = line[7:]
    if "=" in line and not line.startswith("#") and line.split("=", 1)[0].strip() == key:
        v = line.split("=", 1)[1].strip()
        print(v[1:-1] if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'" else v.split(" #", 1)[0].strip())
        break
PY
}

run() {  # run or, in --dry-run, print a command
  if $DRY_RUN; then printf '[dry-run] Would run:'; printf ' %q' "$@"; echo; else "$@"; fi
}

[[ -n "$PROJECT" ]] || PROJECT="$(dotenv_get PROJECT_ID)"
[[ -n "$PROJECT" ]] || PROJECT="$(gcloud config get-value project 2>/dev/null || true)"
[[ -n "$PROJECT" ]] || { echo "[error] No project: pass --project or set PROJECT_ID." >&2; exit 1; }
[[ -n "$NAME_PREFIX" ]] || NAME_PREFIX="$(dotenv_get NAME_PREFIX)"
NAME_PREFIX="${NAME_PREFIX:-dev-gpu}"

if command -v terraform >/dev/null 2>&1; then
  TF_BASE=(terraform -chdir="$INFRA_DIR")
elif command -v mise >/dev/null 2>&1; then
  TF_BASE=(mise exec --cd "$REPO_ROOT" -- terraform -chdir="$INFRA_DIR")
else
  echo "[error] terraform not found (run: mise trust && mise install)." >&2; exit 1
fi

# Same credentials as deploy.sh: @google.com accounts enforce CBA/mTLS on `gcloud auth print-access-token`,
# which fails Terraform with 401 ACCESS_TOKEN_TYPE_UNSUPPORTED; use ADC for @google.com, gcloud token otherwise.
logged_account="$(gcloud config get-value account 2>/dev/null || true)"
if [[ "${logged_account,,}" == *@google.com ]]; then
  unset GOOGLE_OAUTH_ACCESS_TOKEN
  adc_file="${GOOGLE_APPLICATION_CREDENTIALS:-${CLOUDSDK_CONFIG:-$HOME/.config/gcloud}/application_default_credentials.json}"
  if ! $DRY_RUN && [[ ! -f "$adc_file" ]]; then
    echo "[error] Application Default Credentials not found at $adc_file (run: gcloud auth application-default login)." >&2; exit 1
  fi
elif [[ -z "${GOOGLE_OAUTH_ACCESS_TOKEN:-}" ]] && ! $DRY_RUN; then
  GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token 2>/dev/null || true)"
  [[ -n "$GOOGLE_OAUTH_ACCESS_TOKEN" ]] || { echo "[error] No gcloud session (run: gcloud auth login)." >&2; exit 1; }
  export GOOGLE_OAUTH_ACCESS_TOKEN
fi

# --- 1. Preflight: where it is now, and whether the target can host it -------------------------------------------
"${TF_BASE[@]}" init -input=false >/dev/null
"${TF_BASE[@]}" workspace list 2>/dev/null | sed 's/^[* ]*//' | grep -qx "$PROJECT" || {
  echo "[error] No Terraform workspace '$PROJECT' in $INFRA_DIR: run this where deploy.sh manages the project." >&2; exit 1; }
# Our own Terraform calls target the project's workspace without changing the persisted selection.
TF=(env "TF_WORKSPACE=$PROJECT" "${TF_BASE[@]}")
state_attr() {  # ADDRESS ATTRIBUTE -> value from the Terraform state, empty when absent
  { "${TF[@]}" state show -no-color "$1" 2>/dev/null || true; } | sed -nE "s/^ *$2 *= *\"([^\"]+)\".*/\1/p" | head -n1
}
MIG_REGION="$(state_attr google_compute_region_instance_group_manager.gpu region)"
SUBNET_REGION="$(state_attr 'google_compute_subnetwork.subnet[0]' region)"
STATE_BUCKET="$(state_attr google_storage_bucket.gpu_cache name)"
STATE_COMPUTE_REGION="${MIG_REGION:-$SUBNET_REGION}"
BUCKET_HANDED_OVER=false
if [[ -n "$STATE_BUCKET" ]]; then
  [[ "$STATE_BUCKET" == *-cache-* ]] || { echo "[error] Cache bucket '$STATE_BUCKET' does not follow <project>-<prefix>-cache-<region> (custom CACHE_BUCKET_NAME?); move by hand." >&2; exit 1; }
  BUCKET_BASE="${STATE_BUCKET%-cache-*}"
  DETECTED_FROM_REGION="${STATE_COMPUTE_REGION:-${STATE_BUCKET##*-cache-}}"
else
  BUCKET_BASE="$(printf '%s-%s' "$PROJECT" "$NAME_PREFIX" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9-]+/-/g; s/^-+//; s/-+$//')"
  DETECTED_FROM_REGION="$STATE_COMPUTE_REGION"
  [[ -n "$STATE_COMPUTE_REGION" ]] && BUCKET_HANDED_OVER=true
fi
FROM_REGION="${FROM_REGION_ARG:-$DETECTED_FROM_REGION}"
if [[ -z "$FROM_REGION" ]]; then
  # Fallback auto-discovery: inspect existing GCS cache buckets matching <project>-<prefix>-cache-<region>.
  discovered_buckets="$(gcloud storage buckets list --project "$PROJECT" --format='value(name)' 2>/dev/null \
    | grep -E "^${BUCKET_BASE}-cache-[a-z]+-[a-z]+[0-9]+$" | sort -u || true)"
  bucket_count="$(printf '%s\n' "$discovered_buckets" | sed '/^$/d' | wc -l | tr -d ' ')"
  if [[ "$bucket_count" -eq 1 ]]; then
    FROM_REGION="${discovered_buckets##*-cache-}"
  elif [[ "$bucket_count" -gt 1 ]]; then
    found_regions="$(printf '%s\n' "$discovered_buckets" | sed "s/^${BUCKET_BASE}-cache-//" | paste -sd, -)"
    echo "[error] Multiple cache buckets found in '$PROJECT' ($found_regions): pass --from=REGION to choose one." >&2; exit 1
  else
    echo "[error] No cache bucket or MIG found in '$PROJECT' (pass --from=REGION or run deploy.sh for a fresh deploy)." >&2; exit 1
  fi
fi
NEW_BUCKET="$BUCKET_BASE-cache-$TO_REGION"
OLD_BUCKET="$BUCKET_BASE-cache-$FROM_REGION"
(( ${#NEW_BUCKET} <= 63 )) || { echo "[error] New bucket name exceeds 63 characters: $NEW_BUCKET" >&2; exit 1; }
if [[ "$FROM_REGION" == "$TO_REGION" ]]; then
  echo "[ok] The deployment is already in $TO_REGION; nothing to do (run deploy.sh if its VM is missing)."
  exit 0
fi
RESUMING=false
[[ "$STATE_BUCKET" == "$NEW_BUCKET" ]] && RESUMING=true
MACHINE="$(state_attr google_compute_instance_template.gpu machine_type)"
for ((i = 0; i < ${#DEPLOY_ARGS[@]}; i++)); do
  a="${DEPLOY_ARGS[$i]}"; next="${DEPLOY_ARGS[$((i + 1))]:-}"
  case "$a" in
    --machine-type=*) MACHINE="${a#*=}" ;;
    --machine-type) MACHINE="$next" ;;
    --gpus=4 | --gpus=8) [[ "${a#*=}" == 8 ]] && MACHINE=g4-standard-384 || MACHINE=g4-standard-192 ;;
    --gpus) [[ "$next" == 8 ]] && MACHINE=g4-standard-384 || MACHINE=g4-standard-192 ;;
  esac
done
MACHINE="${MACHINE:-g4-standard-192}"

target_zones="$(gcloud compute machine-types list --project "$PROJECT" --filter="name=$MACHINE AND zone~^$TO_REGION-" \
  --format='value(zone)' 2>/dev/null | sort | paste -sd, -)"
[[ -n "$target_zones" ]] || { echo "[error] $MACHINE is not offered in any zone of $TO_REGION." >&2; exit 1; }
if [[ -n "$ZONES" ]]; then
  for z in ${ZONES//,/ }; do
    [[ ",$target_zones," == *",$z,"* ]] || { echo "[error] $MACHINE is not offered in $z (offered: $target_zones)." >&2; exit 1; }
  done
fi
gpu_quotas="$(MACHINE="$MACHINE" TO_REGION="$TO_REGION" PROJECT="$PROJECT" \
  QJSON="$(gcloud compute regions describe "$TO_REGION" --project "$PROJECT" --format=json 2>/dev/null || true)" \
  python3 - <<'PY'
import json, os, subprocess
try:
    quotas = json.loads(os.environ.get("QJSON") or "{}").get("quotas", [])
except ValueError:
    quotas = []
family = {"g2": "L4", "g4": "RTX_PRO_6000", "a2": "A100", "a3": "H100"}.get(os.environ.get("MACHINE", "")[:2], "")
gpus = [q for q in quotas if "GPU" in q.get("metric", "") and family in q.get("metric", "") and q.get("limit", 0) > 0]
out = ["%s=%d/%d" % (q["metric"], q["usage"], q["limit"]) for q in gpus]
if not out and family == "RTX_PRO_6000":
    # G4 / RTX PRO 6000 quotas live in Cloud Quotas API rather than legacy compute regions describe.
    p = subprocess.run(
        ["gcloud", "beta", "quotas", "info", "describe", "PREEMPTIBLE-NVIDIA-RTX-PRO-6000-GPUS-per-project-region",
         "--service=compute.googleapis.com", f"--project={os.environ['PROJECT']}", "--format=json"],
        capture_output=True, text=True
    )
    if p.returncode == 0:
        try:
            d = json.loads(p.stdout)
            reg = os.environ["TO_REGION"]
            for di in d.get("dimensionsInfos", []):
                locs = di.get("applicableLocations", [])
                val = di.get("details", {}).get("value")
                if val and int(val) > 0 and (not locs or reg in locs):
                    out.append(f"PREEMPTIBLE_NVIDIA_RTX_PRO_6000_GPUS=limit {val}")
                    break
        except (ValueError, TypeError):
            pass
print(", ".join(out) or "none with a limit > 0")
PY
)"

cat <<EOF
=== Region move for project $PROJECT
  from:          $FROM_REGION (bucket gs://$OLD_BUCKET)$({ $RESUMING || $BUCKET_HANDED_OVER; } && echo "  [resuming an interrupted move: bucket already handed over]")$([[ -n "$STATE_COMPUTE_REGION" && "$STATE_COMPUTE_REGION" != "$FROM_REGION" ]] && printf '\n  current MIG:   %s' "$STATE_COMPUTE_REGION")
  to:            $TO_REGION (bucket gs://$NEW_BUCKET)
  machine type:  $MACHINE, offered in: $target_zones${ZONES:+ (using $ZONES)}
  GPU quotas in $TO_REGION: $gpu_quotas
  cache copy:    $($DO_COPY && echo "yes (everything except runner credentials; boot hook last)" || echo "no (--no-copy)")
  deploy.sh:     --force-move --region=$TO_REGION --machine-type=$MACHINE${ZONES:+ --zones=$ZONES}${DEPLOY_ARGS[*]:+ ${DEPLOY_ARGS[*]}}
The current VM is replaced (the stack goes down until the new VM has resumed it, ~1 h). The old bucket is kept.
EOF
if ! $DRY_RUN && ! $ASSUME_YES; then
  read -r -p "Proceed? [y/N] " answer
  [[ "$answer" =~ ^[Yy]$ ]] || { echo "Aborted."; exit 1; }
fi

TF_EXTRA_VARS=()
env_use_default_vpc="$(dotenv_get USE_DEFAULT_VPC)"
env_default_vpc_name="$(dotenv_get DEFAULT_VPC_NAME)"
[[ -n "$env_use_default_vpc" ]] && TF_EXTRA_VARS+=(-var="use_default_vpc=$env_use_default_vpc")
[[ -n "$env_default_vpc_name" ]] && TF_EXTRA_VARS+=(-var="default_vpc_name=$env_default_vpc_name")

TF_VARS=(-var="project_id=$PROJECT" -var="region=$TO_REGION" -var="name_prefix=$NAME_PREFIX" "${TF_EXTRA_VARS[@]}")

if ! $RESUMING; then
  # --- 2. Hand the old bucket over (kept, unmanaged) --------------------------------------------------------------
  for addr in google_storage_bucket_iam_member.gpu_cache_admin google_storage_bucket.gpu_cache; do
    if "${TF[@]}" state list 2>/dev/null | grep -qx "$addr"; then
      run "${TF[@]}" state rm "$addr"
    fi
  done
  # --- 3. New bucket (+ IAM) before anything else, so the copy runs before the new VM boots -----------------------
  if gcloud storage buckets describe "gs://$NEW_BUCKET" --project "$PROJECT" >/dev/null 2>&1; then
    echo "[info] gs://$NEW_BUCKET already exists (moving back?): importing it into Terraform."
    run "${TF[@]}" import -input=false "${TF_VARS[@]}" google_storage_bucket.gpu_cache "$NEW_BUCKET"
  fi
  run "${TF[@]}" apply -input=false -auto-approve "${TF_VARS[@]}" \
    -target=google_storage_bucket.gpu_cache -target=google_storage_bucket_iam_member.gpu_cache_admin
fi

# --- 4. Copy the cache (old VM keeps running meanwhile; avoid using the harness during the move) ------------------
if $DO_COPY && ! gcloud storage buckets describe "gs://$OLD_BUCKET" --project "$PROJECT" >/dev/null 2>&1; then
  echo "[warn] gs://$OLD_BUCKET not found: nothing to copy."
elif $DO_COPY; then
  # A fresh move copies over whatever the target holds (the old region is the live copy; the target may keep stale
  # data from an earlier stay). A resumed move never overwrites: anything already in the target was either copied by
  # the interrupted run or written later by the new region's VM (newer deploys, boot hook, harness state); copying
  # the old bucket over it rolled the boot hook and the harness files back once.
  NO_CLOBBER=()
  if $RESUMING || $BUCKET_HANDED_OVER; then NO_CLOBBER=(--no-clobber); fi
  echo "[copy] gs://$OLD_BUCKET -> gs://$NEW_BUCKET (model weights first; can take a while)${NO_CLOBBER[*]:+; resumed move: existing objects are kept}..."
  run gcloud storage rsync -r "${NO_CLOBBER[@]}" --exclude='^(actions-runner-state|boot-hook)/' "gs://$OLD_BUCKET" "gs://$NEW_BUCKET"
  # Boot hook last, so a new VM never resumes before the data it restores is there. Re-armed as hook.sh (also when
  # the old VM was lost mid-resume); a hook disarmed after a real failure stays behind: the pipeline publishes anew.
  hook_src=""
  target_hook=""
  if (( ${#NO_CLOBBER[@]} )); then
    for h in hook.sh running.sh failed.sh; do
      if gcloud storage ls "gs://$NEW_BUCKET/boot-hook/$h" >/dev/null 2>&1; then target_hook="$h"; break; fi
    done
  fi
  for h in hook.sh running.sh; do
    if gcloud storage ls "gs://$OLD_BUCKET/boot-hook/$h" >/dev/null 2>&1; then hook_src="$h"; break; fi
  done
  if [[ -n "$target_hook" ]]; then
    echo "[copy] Keeping the boot hook already in $TO_REGION ($target_hook): it is the same or newer than the old region's."
  elif [[ -n "$hook_src" ]]; then
    run gcloud storage rsync -r --exclude='^(hook|running|failed)\.sh$|^attempts$|^last-shutdown\.txt$' \
      "gs://$OLD_BUCKET/boot-hook" "gs://$NEW_BUCKET/boot-hook"
    run gcloud storage cp "gs://$OLD_BUCKET/boot-hook/$hook_src" "gs://$NEW_BUCKET/boot-hook/hook.sh"
    echo "[copy] Boot hook armed in $TO_REGION (from $hook_src): the new VM resumes the last verified deploy."
  else
    echo "[warn] No armed boot hook to carry over: after the move, run the deploy pipeline once."
  fi
fi

# Runner credentials left in the target bucket (an earlier stay in that region, or an interrupted move) were
# invalidated when the runner re-registered elsewhere under the same name: drop them so the new VM registers fresh
# with the token deploy.sh mints into Secret Manager.
if gcloud storage ls "gs://$NEW_BUCKET/actions-runner-state/" >/dev/null 2>&1; then
  run gcloud storage rm --recursive "gs://$NEW_BUCKET/actions-runner-state"
fi

# --- 5. Tear down the old region's compute/network resources (their replacements would be created first) ---------
if [[ -n "$STATE_COMPUTE_REGION" && "$STATE_COMPUTE_REGION" != "$TO_REGION" ]]; then
  TF_OLD_VARS=(-var="project_id=$PROJECT" -var="region=$STATE_COMPUTE_REGION" -var="name_prefix=$NAME_PREFIX" "${TF_EXTRA_VARS[@]}")
  run "${TF[@]}" destroy -input=false -auto-approve "${TF_OLD_VARS[@]}" \
    -target=google_compute_region_instance_group_manager.gpu -target=google_compute_instance_template.gpu \
    -target=google_compute_subnetwork.subnet -target=google_compute_router_nat.nat -target=google_compute_router.router
fi

# --- 6. Move the MIG -----------------------------------------------------------------------------------------------
# The machine type is passed explicitly: step 5 removed the template from state, so deploy.sh cannot keep it by itself.
DEPLOY_CMD=("$SCRIPT_DIR/deploy.sh" --provider=gcp --env-file="$ENV_FILE" --project="$PROJECT" --region="$TO_REGION" --force-move
  --machine-type="$MACHINE")
[[ -n "$ZONES" ]] && DEPLOY_CMD+=(--zones="$ZONES")
[[ "$NAME_PREFIX" != "dev-gpu" ]] && DEPLOY_CMD+=(--name-prefix="$NAME_PREFIX")
run "${DEPLOY_CMD[@]}" "${DEPLOY_ARGS[@]}"

# --- 7. Record the region for later deploy.sh runs -----------------------------------------------------------------
if [[ -f "$ENV_FILE" ]]; then
  if $DRY_RUN; then
    echo "[dry-run] Would set REGION=$TO_REGION${ZONES:+ ZONES=$ZONES} in $ENV_FILE (stale ZONE/ZONES of ${STATE_COMPUTE_REGION:-$FROM_REGION} cleared)."
  else
    python3 - "$ENV_FILE" "$TO_REGION" "$ZONES" "$FROM_REGION" "$STATE_COMPUTE_REGION" <<'PY'
import os, sys
path, region, zones, old_from, old_compute = sys.argv[1:6]
old_regions = [r for r in (old_from, old_compute) if r and r != region]
seen = set()
out = []
for line in open(path, encoding="utf-8").read().splitlines():
    key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
    if key == "REGION":
        line = f"REGION={region}"
        seen.add(key)
    elif key == "ZONES" and zones:
        line = f"ZONES={zones}"
        seen.add(key)
    elif key in ("ZONES", "ZONE") and any(r in line.split("=", 1)[1] for r in old_regions):
        line = f"{key}="  # zones of the old region would pin deploy.sh back there
    out.append(line)
for key, value in (("REGION", region), ("ZONES", zones)):
    if value and key not in seen:
        out.append(f"{key}={value}")
mode = os.stat(path).st_mode & 0o777
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    fh.write("\n".join(out) + "\n")
os.chmod(tmp, mode)
os.replace(tmp, path)
PY
    echo "[ok] Recorded REGION=$TO_REGION in $ENV_FILE."
  fi
fi

if $TRIGGER_DEPLOY; then
  repo="${GITHUB_REPO:-$(dotenv_get GITHUB_REPO)}"
  run gh workflow run deploy-gpu-machine.yml ${repo:+--repo "$repo"}
fi

cat <<EOF
[done] The MIG now targets $TO_REGION. The new VM resumes the stack from gs://$NEW_BUCKET (~1 h); logs on personal-host:
       /var/log/gpu-dev/gpu-vm.log. If the stack does not come back, run the deploy pipeline once.
       The old bucket was kept. After verifying the new region, delete it with:
         gcloud storage rm --recursive gs://$OLD_BUCKET
EOF
