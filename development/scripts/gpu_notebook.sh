#!/usr/bin/env bash
# Opens development/scripts/gpu_models.ipynb (how to use every model on the GPU dev machine) in JupyterLab from a
# throwaway uv environment: nothing is installed globally. Runs on the developer workstation.
#
# Needs the SSH forward to personal-host, which reaches the GPU machine's private gateway and profile switcher:
#     ssh -N -L 4000:127.0.0.1:4000 -L 3090:127.0.0.1:3090 ubuntu@<personal-host>
#
#   ./development/scripts/gpu_notebook.sh              # open JupyterLab on the notebook
#   ./development/scripts/gpu_notebook.sh --execute    # run every cell headless (switches profiles!), save the
#                                                      # executed copy to /tmp/gpu_models.executed.ipynb
#   ./development/scripts/gpu_notebook.sh --dry-run    # print what would run
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NOTEBOOK="$SCRIPT_DIR/gpu_models.ipynb"
OUT="${GPU_NOTEBOOK_OUT:-/tmp/gpu_models.executed.ipynb}"
MODE=open
DRY_RUN=false
for arg in "$@"; do
  case "$arg" in
    --execute) MODE=execute ;;
    --dry-run) DRY_RUN=true ;;
    -h|--help) sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "[error] Unknown argument: $arg" >&2; exit 1 ;;
  esac
done

DEPS=(--with jupyterlab --with openai --with requests --with pillow --with ipykernel --with nbconvert)
if [[ "$MODE" == execute ]]; then
  CMD=(uv run --no-project "${DEPS[@]}" jupyter nbconvert --to notebook --execute --ExecutePreprocessor.timeout=7200
       --output "$(basename "$OUT")" --output-dir "$(dirname "$OUT")" "$NOTEBOOK")
else
  CMD=(uv run --no-project "${DEPS[@]}" jupyter lab "$NOTEBOOK")
fi

if $DRY_RUN; then
  echo "[dry-run] Would run: ${CMD[*]}"
  exit 0
fi
command -v uv >/dev/null 2>&1 || { echo "[error] uv is required (https://docs.astral.sh/uv/)." >&2; exit 1; }
if ! curl -s -o /dev/null --max-time 5 http://127.0.0.1:4000/health/liveliness; then
  echo "[warn] The gateway does not answer on 127.0.0.1:4000: start the SSH forward first:"
  echo "       ssh -N -L 4000:127.0.0.1:4000 -L 3090:127.0.0.1:3090 ubuntu@<personal-host>"
fi
exec "${CMD[@]}"
