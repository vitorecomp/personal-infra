# `development/` — Cloud & On-Prem GPU Development Workflow

End-to-end automation and runbook for syncing GitHub Actions variables/secrets and managing runners ([`scripts/setup.sh`](./scripts/setup.sh)), provisioning GPU development machines ([`scripts/deploy.sh`](./scripts/deploy.sh)), and deploying the GPU Podman inference & harness stack ([`scripts/deploy_gpu_stack.sh`](./scripts/deploy_gpu_stack.sh)) across **GCP**, **Azure**, and **on-premises** targets.

---

## Directory Layout

```text
development/
├── README.md                         # Complete step-by-step workflow & operations guide
├── .env.example                      # Template for gitignored `development/.env` (synced to GitHub via `gh` by setup.sh)
├── gpu-dev-machine/                  # Podman + podman-compose stack (vLLM DeepSeek-V4.1-Flash, LiteLLM, DeepSeek Harness, reverse tunnels)
│   ├── compose.yml                   # Stack definition; all model, TP, memory & KV-cache parameters live directly here
│   ├── .env.example                  # Runtime .env template written on the GPU VM (mode 0600) by deploy_gpu_stack.sh
│   ├── compose.yml → vllm-server     # vLLM OpenAI server (image only) serving full unquantized DeepSeek-V4.1-Flash
│   ├── litellm/                      # LiteLLM OpenAI-compatible proxy (:4000) backed by vllm-server (:8000); admin UI on :4000/ui
│   ├── litellm-db/                   # Postgres 17 for LiteLLM's admin UI + its daily backup job (restore on a fresh disk from personal-host)
│   ├── deepseek-harness/             # DeepSeek Harness web UI (:3080 Caddy front, passwordless -> 127.0.0.1:3081), default model = private LiteLLM route
│   ├── reverse-tunnel/               # Optional autossh reverse-SSH tunnel containers for LiteLLM, DeepSeek Harness & the profile switcher
│   ├── profiles.json                 # Deployment profiles (DeepSeek only, or + one image model) picked in the switcher UI
│   ├── image-server/                 # vllm-omni (image models): entrypoint reads the effective profile at start, idles without one
│   ├── switcher/                     # Profile switcher web UI + JSON API (:3090), image prompt box
│   ├── host/gpu-profile.sh           # Host applier for switcher requests (gpu-profile.path -> gpu-profile-apply.service)
│   └── log-shipper/                  # Streams the VM journal to personal-host:/var/log/gpu-dev (append-only user, rotated there)
├── infra/
│   ├── gcp/                          # GCP Terraform: Stateless Multi-Zone Regional MIG (Spot/Standard, custom/default VPC) + Same-Region GCS Cache Bucket + Secret Manager runner bootstrap + ephemeral 3 TB Hyperdisk
│   ├── azure/                        # (Planned) Azure GPU VM Terraform
│   └── on-prem/                      # (Planned) On-prem GPU host configuration
└── scripts/
    ├── setup.sh                      # Syncs `development/.env` to GitHub via `gh` (zero-SSH on GCP incl. Regional MIG `--status`; SSH runner setup for azure/on-prem)
    ├── deploy.sh                     # Creates/manages the GPU machine infrastructure (--provider=<gcp|azure|on-prem>, region-level capacity cycling)
    └── deploy_gpu_stack.sh           # Runner-side deploy: host prep, GCS restore, gpu-gcs-sync, podman-compose, boot hook (CI, local, or --resume at boot)
```

---

## Architecture (`--provider=gcp`)

On GCP, `development/` uses a **zero-SSH single-VM Stateless Multi-Zone Regional Managed Instance Group (`dev-gpu-mig`)** paired with a **same-region GCS cache bucket (`<project>-<prefix>-cache-<region>`)** and no separate controller VM. All setup, cache sync, and orchestration work over outbound HTTPS (`443`):

```mermaid
flowchart LR
  W["Workstation (gcloud + gh + setup.sh + deploy.sh)"] -- "gh variable/secret set" --> GH["GitHub Repo & 'gpu' Environment"]
  W -- "Terraform + Secret Manager payload" --> SM["Secret Manager: dev-gpu-runner-bootstrap"]
  GH <-- "Long-poll jobs & git clone (outbound HTTPS 443)" --> G

  subgraph GCP["GCP Region (Custom VPC 10.10.0.0/24 or existing default VPC)"]
    SM -. "secretAccessor (dev-gpu-vm-sa)" .-> G
    MIG["Stateless Multi-Zone Regional MIG: dev-gpu-mig (target_size = 1, ANY shape, allow_changing_zone = YES)"] -- "Cross-zone Spot/repair placement" --> G["dev-gpu-vm-* : g4-standard-192 (SPOT or STANDARD, 50 GB boot)"]
    D[("Ephemeral Data Disk 'data': 3000 GB hyperdisk-balanced (/mnt/data, auto_delete=true)")]
    G --- D
    GCS[("Same-Region GCS Cache Bucket: <project>-dev-gpu-cache-<region> ($0 regional transfer)")]
    G <-- "Boot restore + 15m timer + shutdown --fast flush" --> GCS
  end
```

| Component | Default Spec | Lifecycle & Role |
| :--- | :--- | :--- |
| **Stateless Multi-Zone Regional MIG** (`dev-gpu-mig`) | `google_compute_region_instance_group_manager`, `target_size = 1`, `distribution_policy_target_shape = "ANY"`, `on_repair { allow_changing_zone = "YES" }`, `replacement_method = "SUBSTITUTE"`, `instance_redistribution_type = "NONE"` | Spans all GPU-capable zones in the target region (overridable via `--zones=z1,z2` or `--zone=z1`). Places a single GPU VM in whichever zone has capacity and automatically fails over across zones on Spot preemption or repair without orphaned disks. |
| **Autohealing** (`dev-gpu-health`, opt-in) | Disabled by default (`--autohealing` / `ENABLE_AUTOHEALING=true` to enable): `google_compute_health_check` HTTP `:8090/health` every 60 s, unhealthy after 5 failures; MIG `auto_healing_policies` (`initial_delay_sec = 900`); firewall `*-allow-health-checks` opens only `8090` to Google's health checkers (`35.191.0.0/16`, `130.211.0.0/22`) | `gpu-health` (stdlib Python, `gpu-health.service`, installed first by the startup script) checks **only the GitHub Actions runner service**: healthy for the first 30 min of every boot, then only while the runner service is active. Containers (vLLM, LiteLLM, harness, tunnels) are deliberately **not** checked; `deploy_gpu_stack.sh` reports those. Off by default because external firewall controllers (e.g. GCE Enforcer) delete custom ingress health-check rules; toggling `--autohealing` / `--no-autohealing` never replaces the VM. |
| **Same-Region GCS Cache Bucket** (`<project>-<prefix>-cache-<region>`) | `google_storage_bucket.gpu_cache`, `STANDARD` storage class in `upper(var.region)`, `uniform_bucket_level_access = true`, `public_access_prevention = "enforced"`, `roles/storage.objectAdmin` for `dev-gpu-vm-sa` | Persists `actions-runner-state/` (`.runner`, `.credentials`, `.credentials_rsaparams`), `stacks/gpu-dev-machine/` (`compose.yml`, `.env`), `reverse-tunnel/`, `deepseek-harness/` (`dsh-home`, `workspace`), and `huggingface/` model weights across cross-zone VM recreations (`$0` same-region GCS ↔ GCE transfer). Synced on boot, every 15 min via `gpu-gcs-sync.timer`, right after `deploy_gpu_stack.sh`, and on shutdown (`gpu-gcs-sync --fast`). |
| **GPU VM Template** (`dev-gpu-tpl-*`) | `g4-standard-192` (4× NVIDIA RTX PRO 6000, 192 vCPUs, 720 GB RAM), Ubuntu 24.04, `50 GB` `hyperdisk-balanced` boot disk | Configurable via `--spot` (`SPOT`, `instance_termination_action = "STOP"`, default) or `--no-spot` (`STANDARD` on-demand). On boot, `startup-script` installs Canonical's prebuilt Secure-Boot-signed NVIDIA open driver (`nvidia-driver-*-open` + `linux-modules-nvidia-*-open-$(uname -r)`), Podman, and NVIDIA Container Toolkit CDI, restores runner state, stack config, and model cache from GCS, self-starts/registers `gcp-gpu-runner`, enables `gpu-gcs-sync.timer`, and auto-resumes any deployed stack. |
| **Ephemeral Data Disk** (`device_name = "data"`) | `3000 GB` `hyperdisk-balanced` (`auto_delete = true`, `8,000 IOPS / 750 MiB/s`) | Formatted (`ext4`) and mounted at `/mnt/data` on each VM boot with 16 MiB readahead for fast safetensors loading; holds local `/mnt/data/actions-runner`, `/mnt/data/containers/storage`, `/mnt/data/vllm-cache`, `/mnt/data/huggingface`, `/mnt/data/deepseek-harness`, `/mnt/data/reverse-tunnel`, and `/mnt/data/stacks/gpu-dev-machine`, and is automatically deleted with the VM when failing over across zones. |
| **Runner Bootstrap Secret** (`dev-gpu-runner-bootstrap`) | GCP Secret Manager (`secretAccessor` for `dev-gpu-vm-sa` only) | Holds JSON (`github_repo`, `runner_name`, `runner_labels`, `runner_token`, `runner_pat`) passed via `TF_VAR_*` by `deploy.sh`. Used for initial registration and fallback when GCS `actions-runner-state/` is absent or invalid. Never exposed in Terraform CLI args or logs. |
| **Networking, IAM & Firewall** | Custom VPC (`10.10.0.0/24`) or `default` VPC (`--use-default-vpc`); `dev-gpu-vm-sa` | Ephemeral external IP on `nic0` by default (`enable_external_ip = true`), or Cloud Router + Cloud NAT when disabled. Outbound HTTPS (`443`) is allowed; direct public ingress is disabled by default (`enable_public_ingress = false`), with optional IAP TCP `22` (`35.235.240.0/20`) for admin debugging only. The only other ingress is the autohealing probe port (`8090`) from Google's health-check ranges. |

---

## Step-by-Step Workflow

### Step 1 — Authenticate `gcloud` & `gh` CLI

No service-account JSON keys, cloud credentials, or hardcoded GCP project IDs are stored in the repository or in GitHub. Everything runs from your logged-in workstation CLIs:

```bash
# 1. Authenticate gcloud and select the target GCP project
gcloud auth login
gcloud config set project <YOUR_GCP_PROJECT_ID>

# Verify active account & project
gcloud config get-value account
gcloud config get-value project

# If using a corporate *@google.com account (CBA/mTLS-bound access tokens),
# also log in with Application Default Credentials once — deploy.sh detects
# *@google.com automatically and routes Terraform through ADC:
gcloud auth application-default login

# 2. Authenticate GitHub CLI (`setup.sh` and `deploy.sh` use `gh` to sync secrets/vars & mint runner tokens)
gh auth login
gh auth status
```

---

### Step 2 — Lock Down Public PRs, Configure `development/.env`, & Sync GitHub (`setup.sh`)

#### 2.1 Lock Down Public PRs First (Before Attaching a Self-Hosted Runner)

If the target repository is **public**, lock down Pull Requests in GitHub before attaching the runner so external forks can never execute `runs-on: self-hosted`:

1. **Disable or Restrict Public PRs:**
   - **Settings → General → Features → Pull requests** → either **uncheck Pull requests** completely or **restrict pull request creation to collaborators only**.
2. **Fork Workflow Approval Gate (if PRs stay enabled):**
   - **Settings → Actions → General → Fork pull request workflows from outside collaborators** → select **"Require approval for all external contributors"**.
3. **Protected `gpu` Environment Gate:**
   - **Settings → Environments → `gpu`** → restrict **Deployment branches** to `Selected branches: main` and add yourself under **Required reviewers** (`setup.sh` creates the `gpu` environment automatically if missing, without overwriting protection rules you configure).
4. **Workflow YAML (`on:` triggers):**
   - Workflows using `runs-on: self-hosted` (such as [`.github/workflows/deploy-gpu-machine.yml`](../.github/workflows/deploy-gpu-machine.yml)) must trigger only on `workflow_dispatch` or `push: branches: [main]`—never `pull_request` or `pull_request_target`.

#### 2.2 Create & Fill In `development/.env`

Copy [`.env.example`](./.env.example) to `development/.env` (gitignored and enforced `chmod 600`):

```bash
cp -n development/.env.example development/.env
chmod 600 development/.env
```

All supported keys in `development/.env`:

| Key in `development/.env` | Default in `.env.example` | Used / Synced Where | Purpose |
| :--- | :--- | :--- | :--- |
| **`GITHUB_REPO`** | `vitorecomp/personal-infra` | `gh --repo` + Secret Manager payload | Target `owner/repo` for variables, secrets, and runner self-registration. |
| **`GITHUB_ENV`** | `gpu` | `gh --env` | GitHub Environment holding GPU stack secrets and variables. |
| **`GH_TOKEN`** | *(empty)* | Local `gh` auth | Optional token override when `gh auth login` is not active (falls back to root `.env` `GH_TOKEN` / `GITHUB_TOKEN`). |
| **`GPU_RUNNER`** | `gcp-gpu` | **Repo Variable** `GPU_RUNNER` + runner label | Selects which runner pool executes `deploy-gpu-machine.yml` (`gcp-gpu`, `azure-gpu`, `on-prem-gpu`). |
| **`GPU_RUNNER_LABELS`** | `["self-hosted","linux","x64","gcp-gpu"]` | **Repo Variable** `GPU_RUNNER_LABELS` | Full JSON label array synced for `runs-on:`. |
| **`RUNNER_NAME`** / **`RUNNER_LABELS`** | `gcp-gpu-runner` / `self-hosted,linux,x64,gcp-gpu` | Secret Manager + runner config | Self-hosted runner name and comma-separated labels registered by the GPU VM on boot. |
| **`RUNNER_PAT`** | *(empty)* | `TF_VAR_runner_pat` → Secret Manager | Optional repo-scoped Fine-Grained PAT (**Administration: Read & Write**). When empty, `deploy.sh` auto-mints a 1-hour registration token via `gh api` and `gs://$CACHE_BUCKET/actions-runner-state/` persists `.runner` / `.credentials` across cross-zone Spot recreations. |
| **`PROJECT_ID`** | *(empty)* | `deploy.sh` / `setup.sh --status` | Optional GCP project override (defaults to active `gcloud config get-value project`). |
| **`REGION`** / **`ZONES`** / **`ZONE`** | *(empty)* | `deploy.sh` / `setup.sh --status` | Optional GCP region (default `europe-west4`), comma-separated `ZONES` list within `REGION` (default: all GPU-capable zones in the region), and optional single-`ZONE` override. |
| **`CACHE_BUCKET_NAME`** | *(empty)* | GCP Terraform (`cache_bucket_name`) | Optional same-region GCS cache bucket name override (defaults to `<project_id>-<name_prefix>-cache-<region>`). |
| **`USE_SPOT`** | `true` | GCP Terraform (`use_spot`) | `true` provisions a Spot GPU VM auto-healed across zones by the Regional MIG; `false` provisions a Standard on-demand GPU VM. |
| **`USE_DEFAULT_VPC`** / **`DEFAULT_VPC_NAME`** | `false` / `default` | GCP Terraform (`use_default_vpc`) | Set `true` (or pass `--use-default-vpc`) to attach the MIG to an existing VPC instead of creating `dev-gpu-vpc`. |
| **`ENABLE_INGRESS_FIREWALLS`** | `true` | GCP Terraform (`enable_ingress_firewalls`) | Manage VPC ingress firewall rules in Terraform (set `false` if external org policies manage VPC ingress). |
| **`ENABLE_AUTOHEALING`** | `false` | GCP Terraform (`enable_autohealing`) | Opt-in MIG HTTP autohealing on `gpu-health` (`--autohealing` / `--no-autohealing` in `deploy.sh`). |
| **`SSH_PROXY_CIDRS`** | `35.235.240.0/20` | GCP VPC firewall (`allow-iap-ssh`) | Proxy CIDR ranges allowed on TCP `22` for optional admin debugging (defaults to GCP IAP). |
| **`LITELLM_MASTER_KEY`** | `__generate__` | **`gpu` Secret** `LITELLM_MASTER_KEY` | Master Bearer key for `litellm` and `deepseek-harness`. When `__generate__` (or empty), `setup.sh` generates a random `sk-...` key once, **saves it back into `development/.env` (`0600`)**, and uploads it to GitHub Secrets. |
| **`HF_TOKEN`** | *(empty)* | **`gpu` Secret** `HF_TOKEN` *(if set)* | Optional Hugging Face read token to avoid rate limits pulling `deepseek-ai/DeepSeek-V4.1-Flash`. |
| **`ENABLE_REVERSE_TUNNELS`** | `false` | **`gpu` Variable** `ENABLE_REVERSE_TUNNELS` | `true` starts `litellm-tunnel` + `deepseek-harness-tunnel`; `false` starts only `vllm-server`, `litellm`, and `deepseek-harness`. |
| **`TUNNEL_SSH_HOST`** | *(empty)* | **`gpu` Variable** `TUNNEL_SSH_HOST` | Bastion/workstation hostname or IP receiving the reverse SSH tunnels (required when `ENABLE_REVERSE_TUNNELS=true`). |
| **`TUNNEL_SSH_PORT`** / **`TUNNEL_SSH_USER`** | `22` / *(empty)* | **`gpu` Variables** | SSH port and username on `TUNNEL_SSH_HOST`. |
| **`TUNNEL_SSH_KEY_FILE`** | `__generate__` | **`gpu` Secret** `TUNNEL_SSH_PRIVATE_KEY` | When `__generate__`, `setup.sh` creates `~/.ssh/gpu_tunnel_ed25519` (+ `.pub`), saves its path in `development/.env`, and uploads the private key as `TUNNEL_SSH_PRIVATE_KEY`. |
| **`TUNNEL_KNOWN_HOSTS`** | *(empty)* | **`gpu` Variable** `TUNNEL_KNOWN_HOSTS` | Pinned `ssh-keyscan` line(s) **or** a local `known_hosts` file path. |
| **`TUNNEL_BIND_ADDRESS`** | `127.0.0.1` | **`gpu` Variable** `TUNNEL_BIND_ADDRESS` | Address bound on `TUNNEL_SSH_HOST` (`127.0.0.1` or `0.0.0.0`). |
| **`REMOTE_LITELLM_PORT`** / **`REMOTE_HARNESS_PORT`** | `4000` / `3080` | **`gpu` Variables** | Remote ports opened on `TUNNEL_SSH_HOST` forwarding to `litellm:4000` and `deepseek-harness:3080`. |
| **`LITELLM_TUNNEL_SSH_*`** / **`HARNESS_TUNNEL_SSH_*`** | *(empty)* | **`gpu` Variables** *(if set)* | Optional per-tunnel `_HOST`, `_PORT`, `_USER` overrides (inherit `TUNNEL_SSH_*` when empty). |
| **`GPU_TARGET_MODE`** | `local` | **`gpu` Variable** `GPU_TARGET_MODE` | Runner-to-GPU target mode: `local` (default on GCP Regional MIG since the runner runs directly on the GPU VM), `auto`, or `ssh` (external hosts). |
| **`GPU_SSH_HOST`** / **`GPU_SSH_KEY_FILE`** / **`GPU_SSH_KNOWN_HOSTS`** | *(empty)* | **`gpu` Vars & Secret** `GPU_SSH_PRIVATE_KEY` | Non-GCP SSH target and private key file path when `GPU_TARGET_MODE=ssh`. |
| **`TRIGGER_DEPLOY`** | `false` | Post-setup `gh workflow run` | Set `true` (or pass `--trigger-deploy`) to immediately dispatch `deploy-gpu-machine.yml` after setup finishes. |

#### 2.3 Run `setup.sh --provider=gcp` (Purely Local `gh` Sync, Zero SSH)

On GCP (`--provider=gcp` without `--host`), [`setup.sh`](./scripts/setup.sh) **never opens SSH**—it only syncs `development/.env` to GitHub via `gh`, and inspects `--status` / executes `--remove` via `gh api` and `gcloud`:

```bash
# 1. Preview all `gh` variable/secret sync commands (safe, read-only)
./development/scripts/setup.sh --provider=gcp --dry-run

# 2. Generate any `__generate__` secrets locally and sync Repo & `gpu` Environment via `gh`
./development/scripts/setup.sh --provider=gcp

# Check GitHub runner online/offline state & GCP Regional MIG instances anytime (zero SSH)
./development/scripts/setup.sh --provider=gcp --status
```

> **Note:** SSH runner installation in `setup.sh` is retained for `--provider=azure`, `--provider=on-prem`, or when an explicit `--host=user@ip` is provided (e.g., `./development/scripts/setup.sh --provider=on-prem --host=dev@192.0.2.10`).

---

### Step 3 — Preview & Provision the Regional MIG (`deploy.sh`)

#### 3.1 Preview (`--dry-run`)

Always run `--dry-run` first to verify your resolved `gcloud` account, credential mode (`gcloud` token vs. ADC), active project, region/zones, GCS cache bucket, Spot/Standard setting, VPC mode, and Terraform commands:

```bash
./development/scripts/deploy.sh --provider=gcp --dry-run
./development/scripts/deploy.sh --provider=gcp --no-spot --use-default-vpc --dry-run
./development/scripts/deploy.sh --provider=gcp --gpus=8 --dry-run
./development/scripts/deploy.sh --provider=gcp --region=europe-west2 --zones=europe-west2-b,europe-west2-c --dry-run
./development/scripts/deploy.sh --provider=gcp --cycle-regions --loop=5 --dry-run
```

#### 3.2 Provision the Multi-Zone Regional MIG (`deploy.sh`)

```bash
# Default: Spot GPU VM in the Regional MIG (custom VPC, spans all GPU zones in europe-west4)
./development/scripts/deploy.sh --provider=gcp

# Standard (on-demand) GPU VM attached to the existing 'default' VPC
./development/scripts/deploy.sh --provider=gcp --no-spot --use-default-vpc

# 8 GPUs instead of 4: g4-standard-384 (8x RTX PRO 6000, 2x the cost); --gpus=4 goes back to g4-standard-192
./development/scripts/deploy.sh --provider=gcp --gpus=8

# Pin specific zones and/or override the regional GCS cache bucket name
./development/scripts/deploy.sh --provider=gcp --region=europe-west2 --zones=europe-west2-b,europe-west2-c --cache-bucket=my-gpu-cache

# Cycle across all GPU-capable regions every 5 minutes until Spot capacity opens
./development/scripts/deploy.sh --provider=gcp --spot --cycle-regions --loop=5

# Or cycle through a specific priority list of regions
./development/scripts/deploy.sh --provider=gcp --regions=europe-west4,europe-west2,europe-west1,us-central1,us-east4 --loop=5
```

**GPU count (`--gpus=4|8`).** `--gpus=8` selects `g4-standard-384` (8x RTX PRO 6000, 768 GB VRAM), `--gpus=4` the default
`g4-standard-192`; both shapes hold every DeepSeek-V4.1-Flash weight in VRAM, fewer GPUs cannot. Changing it replaces
the VM (template change; the MIG deletes the old VM first, so the GPU quota only needs the new count). Nothing else
changes: the new VM restores the cache and its boot hook resumes the stack, and `deploy_gpu_stack.sh` (pipeline and
boot) counts the GPUs and sets `VLLM_TENSOR_PARALLEL_SIZE` (vLLM `--tensor-parallel-size`) to 8 or 4 in the stack's
`.env`. Later `deploy.sh` runs keep the deployed machine type unless `--gpus`/`--machine-type` is passed. The 8-GPU
shape is offered in fewer zones (in asia-northeast1 only `-b`), so Spot stockouts are likelier.

**What `deploy.sh --provider=gcp` handles automatically:**
1. **Smart Credential Selection (`--adc` / `--gcloud-token`):** Uses `GOOGLE_OAUTH_ACCESS_TOKEN` for standard accounts, and automatically switches to Application Default Credentials (`~/.config/gcloud/application_default_credentials.json`) for `*@google.com` CBA accounts.
2. **API Enablement & Per-Project Workspace:** Enables `compute.googleapis.com`, `secretmanager.googleapis.com`, `storage.googleapis.com`, `iap.googleapis.com`, `oslogin.googleapis.com`, and `iam.googleapis.com`, initializes Terraform, and selects/creates workspace `development/infra/gcp/terraform.tfstate.d/<project_id>/`.
3. **Zero-Leak Runner Bootstrap Auth:** Uses `RUNNER_PAT` if set in `development/.env`, or auto-mints a 1-hour GitHub runner registration token via `gh api`, passing it exclusively via `TF_VAR_runner_pat` / `TF_VAR_runner_token` into GCP Secret Manager (`dev-gpu-runner-bootstrap`).
4. **Regional MIG Provisioning & Region Cycling:** Queries `gcloud compute machine-types list` once to discover all GPU-capable zones per region, applies the Stateless Multi-Zone Regional MIG (`dev-gpu-mig`, `target_size = 1`, `distribution_policy_target_shape = "ANY"`, `allow_changing_zone = "YES"`) + same-region GCS cache bucket (`google_storage_bucket.gpu_cache`), and polls `gcloud compute instance-groups managed list-instances --region=<region>` for up to 90s (`18 * 5s`) to verify `RUNNING` status (showing whichever zone GCE selected). On `QUOTA_EXCEEDED` or region exhaustion it cleans up the probe MIG/template (and empty probe bucket) and tries the next region (or leaves the MIG active on the final candidate when `--stage-terminated` is enabled / `--loop` is not set).
5. **Lean, rarely-changing `startup-script` (machine + runner only):** Logged to `/var/log/gpu-mig-bootstrap.log` (and the journal, shipped to `personal-host`). Its only job is to bring the machine up and make the runner operational, so **changing the stack, the model, the logging or the restore logic never needs `deploy.sh`**; those live in [`deploy_gpu_stack.sh`](./scripts/deploy_gpu_stack.sh) and reach the VM through the pipeline:
   - Installs the `gpu-health` autohealing probe (runner service only), formats/mounts `/dev/disk/by-id/google-data` at `/mnt/data`.
   - Creates `github-runner` (passwordless sudo, `/opt/actions-runner -> /mnt/data/actions-runner`), installs the runner's OS packages and Canonical's prebuilt Secure-Boot-signed NVIDIA open driver (kept here because it can need a reboot, which would kill a runner job).
   - Writes `/etc/gpu-cache-bucket`, restores `actions-runner-state/` from `gs://$CACHE_BUCKET` (or registers fresh from Secret Manager `dev-gpu-runner-bootstrap` and saves the new credentials), and starts `gcp-gpu-runner`.
   - **Boot hook (failsafe auto-resume):** if the last successful pipeline published `gs://$CACHE_BUCKET/boot-hook/hook.sh`, it is moved to `running.sh` *before* it runs, detached as `gpu-boot-hook.service` (3 h timeout), after the runner is up. The hook restores an immutable snapshot of the last *verified* deploy (`boot-hook/stack-<time>-<sha>/`: compose files, `.env`, deploy script) and runs that `deploy_gpu_stack.sh --resume`, so a pipeline that later fails can never be resumed. Only a clean exit puts it back (`hook.sh`); a failure or a timeout disarms it at once (`failed.sh`). A run whose VM was lost (Spot preemption, autohealing, crash: `running.sh` left behind) is not a hook failure, so the next boot retries it, at most 4 attempts in a row (`boot-hook/attempts`), then disarms it. Nothing depends on the shutdown script: GCE does not run it on Spot preemption (verified on a compute-bench replica). The next successful pipeline publish resets everything.

Verify the GPU VM and GitHub runner are online (zero SSH):

```bash
./development/scripts/setup.sh --provider=gcp --status
```

---

### Step 4 — Deploy the Podman Stack & Cross-Zone Spot Failover

Once `./development/scripts/setup.sh --provider=gcp --status` shows your self-hosted runner (`gcp-gpu-runner`) is **online**:

1. **Deploy via GitHub Actions:** Push a change under `development/gpu-dev-machine/**` to `main`, trigger [`.github/workflows/deploy-gpu-machine.yml`](../.github/workflows/deploy-gpu-machine.yml) manually (`workflow_dispatch`), or run:
   ```bash
   ./development/scripts/setup.sh --provider=gcp --sync-github-only --trigger-deploy
   ```
2. **Direct Local Execution (`GPU_TARGET_MODE=local`):** Because the runner runs directly on the GPU VM in `dev-gpu-mig`, [`deploy_gpu_stack.sh`](./scripts/deploy_gpu_stack.sh) executes locally:
   - Waits for the startup script and for a running boot hook (never two deploys at once), then restores `reverse-tunnel/`, `deepseek-harness/`, `vllm-cache/` and `huggingface/` (relinking the HF snapshot symlinks from the saved manifest) from the GCS cache **into empty targets only** (a fresh VM; newer local state is never overwritten).
   - Ensures Podman + `podman-compose`, storage on `/mnt/data`, `netavark` + `pids_limit = 65536`, the journald log driver + a persistent journal (for `log-shipper`), the NVIDIA container toolkit + `/etc/cdi/nvidia.yaml`, and installs `gpu-gcs-sync` + its 15-minute timer.
   - Syncs `development/gpu-dev-machine/` (plus a copy of itself under `.deploy/`) to `/mnt/data/stacks/gpu-dev-machine`, writes mode-`0600` `.env` (plus the tunnel SSH key), and runs `podman-compose -f compose.yml up -d --build`.
   - Runs `gpu-gcs-sync --fast` (output redacted: the bucket name embeds the project ID) so the stack files, `.env` and the deploy script are in the GCS cache, waits for the model, checks the harness, and only then **publishes the boot hook** (snapshot + `hook.sh`, older snapshots removed) so the next VM boot resumes this revision.
3. **Automatic Spot Preemption & Cross-Zone Failover Recovery:**
   - When a Spot VM is preempted or repaired, `shutdown-script` stops Podman containers gracefully (`podman stop -t 10 --all`), flushes small state (`stacks/gpu-dev-machine/`, `reverse-tunnel/`, `deepseek-harness/`, `actions-runner-state/`) via `/usr/local/bin/gpu-gcs-sync --fast`, and unmounts `/mnt/data` (`auto_delete = true` deletes the ephemeral Hyperdisk cleanly with zero orphaned disks). Meanwhile, the 15-minute `gpu-gcs-sync.timer` keeps `huggingface/` model weights synced to GCS while the VM is running.
   - `dev-gpu-mig` (`distribution_policy_target_shape = "ANY"`, `on_repair { allow_changing_zone = "YES" }`, `replacement_method = "SUBSTITUTE"`) schedules a replacement VM in any available GPU zone within the region—even if the original zone is out of capacity.
   - On boot in the new zone, `startup-script` restores the runner state from `gs://$CACHE_BUCKET`, starts `gcp-gpu-runner`, and runs the armed boot hook, which redeploys the last successful revision from the same-region GCS cache (`$0` transfer) **without a new CI run**. If that resume fails, the stack waits for the next pipeline run (the hook stays disarmed until then).

| Service in [`compose.yml`](./gpu-dev-machine/compose.yml) | GPU VM Port | Local Storage on `/mnt/data` & Regional GCS Cache | Role & Configuration |
| :--- | :--- | :--- | :--- |
| **`vllm-server`** | `127.0.0.1:8000` (OpenAI API) | `/mnt/data/huggingface` *(synced ↔ `gs://$CACHE_BUCKET/huggingface/`)* + `/mnt/data/vllm-cache` *(local JIT cache)* | `vllm serve` serving full unquantized `deepseek-ai/DeepSeek-V4.1-Flash` (tensor parallel size = GPU count, 4 or 8, all weights in VRAM, Engram tables in host RAM, DSpark speculative decoding, `--gpu-memory-utilization=0.95`, `--kv-cache-dtype=fp8`, context window `--max-model-len` 262144 on 8 GPUs / 65536 on 4 (set with the TP size); measured results and rejected options under *vLLM performance* below). **All model & memory parameters are version-controlled directly in [`compose.yml`](./gpu-dev-machine/compose.yml)**—not pipeline variables. |
| **`litellm`** | `127.0.0.1:4000` | — | OpenAI-compatible gateway authenticated with `LITELLM_MASTER_KEY`, routing model aliases to `http://vllm-server:8000/v1`. Admin UI on `:4000/ui`: user `admin`, password `LITELLM_MASTER_KEY`. |
| **`litellm-db`** | — (podman network only) | `/mnt/data/litellm-db/pgdata` *(not in GCS: restored from personal-host)* | Postgres 17 holding the admin UI's logins, virtual keys, users and spend logs (LiteLLM migrates the schema at start). Password derived from `LITELLM_MASTER_KEY` (applied to the role at every start; masked in the Actions log). On an empty data dir (a replaced VM), its first start loads the newest backup from personal-host before it accepts connections; see *LiteLLM admin UI & database backups* below. |
| **`litellm-db-backup`** | Outbound SSH | `/mnt/data/litellm-db/backups` (newest 7 dumps) | One `pg_dump` a day (gzip), kept on the data disk and pushed to `BACKUP_SSH_USER@BACKUP_SSH_HOST` (default `gpubackup@TUNNEL_SSH_HOST`, same key as the tunnels), which keeps the newest 14 in `/var/backups/gpu-dev/litellm/`. |
| **`deepseek-harness`** | `127.0.0.1:3080` | `/mnt/data/deepseek-harness/{dsh-home,workspace}` *(synced ↔ `gs://$CACHE_BUCKET/deepseek-harness/`)* | Runs `@deepseek-ai/dsh` web UI (`127.0.0.1:3081` behind a Caddy front on container `0.0.0.0:3080` that logs you in without a password), with the private `litellm` route (`http://litellm:4000/v1`, `LITELLM_MASTER_KEY`) as its default model. |
| **`litellm-tunnel`** *(optional)* | Outbound SSH | `/mnt/data/reverse-tunnel` *(synced ↔ `gs://$CACHE_BUCKET/reverse-tunnel/`)* | Started only when `ENABLE_REVERSE_TUNNELS=true`; `autossh` reverse-forwards `TUNNEL_SSH_HOST:REMOTE_LITELLM_PORT` → `litellm:4000`. |
| **`deepseek-harness-tunnel`** *(optional)* | Outbound SSH | `/mnt/data/reverse-tunnel` *(synced ↔ `gs://$CACHE_BUCKET/reverse-tunnel/`)* | Started only when `ENABLE_REVERSE_TUNNELS=true`; `autossh` reverse-forwards `TUNNEL_SSH_HOST:REMOTE_HARNESS_PORT` → `deepseek-harness:3080`. |
| **`image-server`** | `image-server:8091` (podman network; through LiteLLM) | `/mnt/data/huggingface` (shared HF cache) | vllm-omni v0.34.0 serving the active profile's image model on the GPU memory vLLM leaves free; idle in "DeepSeek only". See *Deployment profiles* below. |
| **`gpu-switcher`** | `127.0.0.1:3090` | `/mnt/data/gpu-profile` (choice, status; `active` synced ↔ `gs://$CACHE_BUCKET/gpu-profile/`) | Private web UI + JSON API: switch profiles, per-GPU memory, health, image prompt box. |
| **`switcher-tunnel`** *(optional)* | Outbound SSH | `/mnt/data/reverse-tunnel/state/switcher` | Reverse tunnel to personal-host `127.0.0.1:3090` (harness tunnel's host/user). |
| **`log-shipper`** *(with the tunnels)* | Outbound SSH | `/mnt/data/reverse-tunnel/state/logs` (journal cursor) | Streams the VM's journal (startup script, boot hook, runner, every container, kernel) with tokens/keys redacted to `LOG_SSH_USER@LOG_SSH_HOST` (default `gpulog@TUNNEL_SSH_HOST`, same key as the tunnels). On `personal-host` the append-only `gpulog` user writes `/var/log/gpu-dev/gpu-vm.log` (readable by the `adm` group), rotated hourly with a 50 MiB cap and 14 rotations (`bootstrap_vm.py --tunnel-pubkey-file`). Read it with `ssh ubuntu@personal-host tail -f /var/log/gpu-dev/gpu-vm.log`. |

**Up/down notifications:** [`cloud/gpu-watch`](../cloud/gpu-watch) runs on `personal-host` (not in this stack) and probes these tunnels there (`127.0.0.1:4000` LiteLLM, `127.0.0.1:3090` switcher) every 30 s: it posts to the ntfy topic `NTFY_CHANNEL` when this machine goes **DOWN** (~2 min unreachable), comes **UP**, and when DeepSeek is **READY** (LiteLLM answers 200 and vLLM is healthy), and warns once when it stays UP for 30 min without READY.

**Image dependency locks:** the images built here (`litellm`, `deepseek-harness`, ...) are rebuilt on every fresh data disk, so their dependencies are locked: [`litellm/constraints.txt`](./gpu-dev-machine/litellm/constraints.txt) (every Python package) and [`deepseek-harness/package-lock.json`](./gpu-dev-machine/deepseek-harness/package-lock.json) (`npm ci`). On 2026-12-04 an unpinned `opentelemetry-api` release made LiteLLM answer 500 to every request after a VM recreation. [`gpu-images.yml`](../.github/workflows/gpu-images.yml) builds and smoke-tests these images on every change and weekly.

> **Optional Admin Debugging / Local Port-Forward via IAP:** If you disable reverse tunnels (`ENABLE_REVERSE_TUNNELS=false`) and want temporary local access or log inspection (`/var/log/gpu-mig-bootstrap.log`), inspect the active Regional MIG instance (and whichever zone GCE placed it in) and tunnel over IAP:
> ```bash
> eval "$(terraform -chdir=development/infra/gcp output -raw list_instances_command)"
> gcloud compute ssh <MIG_INSTANCE_NAME> \
>   --project="$(gcloud config get-value project)" \
>   --zone="<INSTANCE_ZONE>" \
>   --tunnel-through-iap \
>   -- -N -L 4000:127.0.0.1:4000 -L 3080:127.0.0.1:3080
> ```

---

## GitHub Variables & Secrets Reference

All items below are populated automatically from `development/.env` when you run `./development/scripts/setup.sh --provider=gcp`:

### 1. Repository Variables (`Settings → Secrets and variables → Actions → Variables`)

> **Why Repository-level?** GitHub Actions evaluates `runs-on:` before loading Environment variables, so runner pool selection lives in Repository Variables.

| Variable | Required | Default / Example | Description |
| :--- | :--- | :--- | :--- |
| **`GPU_RUNNER`** | **Recommended** | `gcp-gpu` *(or `azure-gpu`, `on-prem-gpu`)* | Controls which self-hosted runner pool executes `deploy-gpu-machine.yml` (`["self-hosted","linux","x64","<GPU_RUNNER>"]`). |
| **`GPU_RUNNER_LABELS`** | Optional | `["self-hosted","linux","x64","gcp-gpu"]` | Full JSON label array override for `runs-on:` if custom label combinations are needed instead of `GPU_RUNNER`. |

### 2. `gpu` Environment Secrets (`Settings → Environments → gpu → Environment secrets`)

| Secret | Required | Description |
| :--- | :--- | :--- |
| **`LITELLM_MASTER_KEY`** | **Yes** | Master Bearer key securing `litellm` and injected into `deepseek-harness` (auto-generated once by `setup.sh` when `LITELLM_MASTER_KEY=__generate__`). |
| **`TUNNEL_SSH_PRIVATE_KEY`** | When tunnels enabled | OpenSSH private key uploaded from `TUNNEL_SSH_KEY_FILE` in `development/.env`, used by `litellm-tunnel` and `deepseek-harness-tunnel`. |
| **`HF_TOKEN`** | Optional | Hugging Face read token to avoid rate limits when downloading `deepseek-ai/DeepSeek-V4.1-Flash`. |
| **`GPU_SSH_PRIVATE_KEY`** | Optional (non-GCP) | SSH private key uploaded from `GPU_SSH_KEY_FILE` when `GPU_TARGET_MODE=ssh` targets an external `GPU_SSH_HOST`. |
| **`TUNNEL_SSH_HOST`**, **`TUNNEL_KNOWN_HOSTS`** (+ `LITELLM_`/`HARNESS_TUNNEL_SSH_HOST`, `GPU_SSH_HOST`, `GPU_SSH_KNOWN_HOSTS`) | When set | Host names/IPs and host keys of personal machines. `setup.sh` stores them as secrets (masked in this public repo's logs) and deletes same-named variables; the workflow falls back to variables. |

### 3. `gpu` Environment Variables (`Settings → Environments → gpu → Environment variables`)

> **Note:** Model, tensor-parallelism, and memory settings are intentionally **not** pipeline variables—edit [`development/gpu-dev-machine/compose.yml`](./gpu-dev-machine/compose.yml) to change them.

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| **`GPU_TARGET_MODE`** | Optional | `local` *(in `.env.example`; `auto` workflow fallback)* | Execution mode for `deploy_gpu_stack.sh`: `local` (default for self-registering GCP MIG runner), `auto`, or `ssh`. |
| **`ENABLE_REVERSE_TUNNELS`** | Optional | `false` *(or `true` if `TUNNEL_SSH_HOST` set)* | `true` starts `litellm-tunnel` + `deepseek-harness-tunnel`; `false` starts only `vllm-server`, `litellm`, and `deepseek-harness`. |
| **`TUNNEL_SSH_HOST`** | When tunnels enabled | — | *(Now synced as a secret, see above.)* Remote host receiving the reverse-forwarded ports. |
| **`TUNNEL_SSH_USER`** | When tunnels enabled | — | SSH username on `TUNNEL_SSH_HOST`. |
| **`TUNNEL_SSH_PORT`** | Optional | `22` | SSH port on `TUNNEL_SSH_HOST`. |
| **`TUNNEL_KNOWN_HOSTS`** | Optional | *(accept-new TOFU)* | *(Now synced as a secret.)* Pinned `ssh-keyscan` line(s) for `TUNNEL_SSH_HOST` (enforces `StrictHostKeyChecking=yes`). |
| **`TUNNEL_BIND_ADDRESS`** | Optional | `127.0.0.1` | Interface bound on `TUNNEL_SSH_HOST` (`127.0.0.1` or `0.0.0.0`). |
| **`REMOTE_LITELLM_PORT`** | Optional | `4000` | Port opened on `TUNNEL_SSH_HOST` forwarding to `litellm:4000`. |
| **`REMOTE_HARNESS_PORT`** | Optional | `3080` | Port opened on `TUNNEL_SSH_HOST` forwarding to `deepseek-harness:3080`. |
| **`LITELLM_TUNNEL_SSH_HOST`** / `_PORT` / `_USER` | Optional | Inherits `TUNNEL_SSH_*` | Optional per-tunnel destination override for `litellm-tunnel`. |
| **`HARNESS_TUNNEL_SSH_HOST`** / `_PORT` / `_USER` | Optional | Inherits `TUNNEL_SSH_*` | Optional per-tunnel destination override for `deepseek-harness-tunnel`. |
| **`GPU_SSH_HOST`** / **`GPU_SSH_KNOWN_HOSTS`** | Optional | — | Target `user@host` and `known_hosts` when `GPU_TARGET_MODE=ssh`. |

---

## Step 5 — Day-2 Operations (Pause/Scale, Switch Spot/Standard, Rotate Secrets, Destroy)

### Pause GPU Compute Billing While Preserving Cached Weights & Configs in GCS
Because the ephemeral `3000 GB` Hyperdisk uses `auto_delete = true` and persistent state lives in the same-region GCS cache bucket (`google_storage_bucket.gpu_cache`), scaling the Regional MIG to `0` deletes both the GPU VM and the Hyperdisk (zero GPU compute and zero Hyperdisk spend while paused) while retaining `huggingface/`, `stacks/gpu-dev-machine/`, `reverse-tunnel/`, `deepseek-harness/`, and `actions-runner-state/` in `gs://<cache-bucket>`:

```bash
# 1. Optional: flush any brand-new model weights to GCS before pausing (configs flush automatically via shutdown-script)
#    On the GPU VM: sudo /usr/local/bin/gpu-gcs-sync

# 2. Pause (scale Regional MIG to 0 — stops GPU compute & Hyperdisk billing)
gcloud compute instance-groups managed resize dev-gpu-mig \
  --size=0 \
  --region="$(terraform -chdir=development/infra/gcp output -raw region)" \
  --project="$(gcloud config get-value project)"

# 3. Resume later (either scale back to 1 or re-run deploy.sh)
./development/scripts/deploy.sh --provider=gcp
```

### Switch Between Spot and Standard (On-Demand) Without Losing State
The Regional MIG `update_policy` uses `replacement_method = "SUBSTITUTE"`, replacing the VM instance from the new template while the startup script restores cached weights, runner credentials, and stack config from the regional GCS bucket:

```bash
# Switch to Standard on-demand
./development/scripts/deploy.sh --provider=gcp --no-spot

# Switch back to Spot
./development/scripts/deploy.sh --provider=gcp --spot
```

### Change the GPU machine's region

The Regional MIG and its GCS cache bucket are region-bound (bucket `<project>-<prefix>-cache-<region>`). Do not use
`deploy.sh --region=<new>` for an existing deployment: it pins the region in its state unless `--force-move`, and with
`--force-move` Terraform would try to replace the non-empty bucket, fail on `force_destroy = false`, and only after
destroying the old MIG. Use:

```bash
./development/scripts/change_region.sh --to=europe-west4 --dry-run                 # preflight + plan (auto-discovers source region)
./development/scripts/change_region.sh --from=europe-west2 --to=europe-west4       # optional --from override; [-- --no-spot ...] extra deploy.sh flags after --
```

It removes the old bucket from Terraform state (kept, with all data), creates the new bucket with a targeted apply
(importing it when moving back), copies the cache (model weights, JIT caches, harness workspace, stack files, tunnel
key; not the runner credentials, the new VM registers fresh) with the boot hook and its snapshot last, then runs
`deploy.sh --force-move --region=<new>` and records `REGION` in `development/.env`. The new VM finds the hook and
resumes the stack by itself (~1 h). The old bucket is left for you to delete once the new region works.

### Deployment profiles & image models (switcher UI)

The stack runs one of four profiles from [`gpu-dev-machine/profiles.json`](./gpu-dev-machine/profiles.json), picked in
the switcher (http://127.0.0.1:3090 through the forward above):

| Profile | vLLM memory share | Image model (LiteLLM name) | vllm-omni layout |
|---|---|---|---|
| `deepseek` (default) | 0.95 | — | — |
| `deepseek-qwen-image` | 0.70 | Qwen-Image-2.1-Turbo (`qwen-image`) | TP 4 (DiT + text encoder) |
| `deepseek-flux2-klein-9b` | 0.70 | FLUX.2-klein-9B (`flux2-klein-9b`) | TP 4 (DiT; text encoder per rank), 4 steps |
| `deepseek-krea2-turbo` | 0.70 | Krea 2 Turbo (`krea-2`) | HSDP over 8 GPUs (no TP), 8 steps, guidance 0 |

- **How a switch runs:** the switcher only writes `/mnt/data/gpu-profile/request`; the host's `gpu-profile.path` unit
  runs `gpu-profile apply`, which validates it against `profiles.json`, waits for the stack lock shared with pipeline
  deploys and the boot hook, saves the choice (`gpu-profile/active`, also in `gs://$CACHE_BUCKET/gpu-profile/`), and
  then either re-runs `deploy_gpu_stack.sh --resume` (vLLM's share changes: vLLM reloads, ~1-5 min warm) or restarts
  only `image-server` (image model to image model). Status and log tail show in the UI.
- **Persistence:** the boot hook's resume and every pipeline deploy apply the saved choice; on a 4-GPU VM the image
  profiles fall back to `deepseek` (no spare memory). The first switch to a model downloads it (gated FLUX.2-klein and
  Krea 2 need their terms accepted for the `HF_TOKEN` account).
- **Memory:** at 0.70 vLLM keeps ~14 GiB/GPU of KV cache (~3.8M tokens: still 8 sequences at 256k); the image model
  takes the ~27 GiB/GPU left. While idle the image model costs nothing; while it renders, DeepSeek slows down on all
  GPUs (TP 8 runs in lockstep), measured in the notebook.
- **Using it:** LiteLLM routes `image` (whatever is loaded, sent as model `auto`) and the per-model names to
  vllm-omni as `openai/` models: OpenAI's image fields at the top level, diffusion settings (`seed`,
  `num_inference_steps`, `guidance_scale`, `true_cfg_scale`, `negative_prompt`) in `extra_body`. `/v1/images/edits`
  takes input images (Qwen-Image up to 10, FLUX.2-klein up to 4, Krea none).
- **Measured (2026-11-30, notebook run through the gateway):**

  | | Qwen-Image-2.1-Turbo | FLUX.2-klein-9B | Krea 2 Turbo |
  |---|---|---|---|
  | Memory per GPU | ~17.5 GiB on 4 GPUs | 20.1 GiB on 4 GPUs | 10.8 GiB on 8 GPUs |
  | 1024x1024 | 4.3 s | 3.2 s (4 steps) | 14.3 s (8 steps) |
  | Other | batch of 4 at 768^2: 7.8 s; conditioned edit 5.7 s | 2/4/8 steps at 768^2: 1.2/1.5/2.2 s; edit 4.7 s; 2-image multi-ref 6.1 s | 2048x2048: 25.8 s |
  | Switch from another image model | ~1 min | ~1 min | ~1.5 min |

  Switching to or from `deepseek` takes ~4-5 min (vLLM reloads). Krea 2 is slower because HSDP gathers its sharded
  weights over PCIe at every step (it has no tensor parallelism). DeepSeek decodes at ~130 tok/s idle and **45-61
  tok/s while an image renders** (-54 to -66%), only during the render. The first switch to a model downloads it;
  Hugging Face's CDN may answer 429 and Podman's restart policy retries.
- **Notebook:** [`scripts/gpu_models.ipynb`](./scripts/gpu_models.ipynb) shows every model's features (DeepSeek
  thinking modes, reasoning effort, streaming, tools, structured output, prefix cache, 256k context; each image model's
  options, editing and multi-reference; LLM speed during a render). `./development/scripts/gpu_notebook.sh` opens it
  in a throwaway uv environment (`--execute` runs it headless; it switches profiles and ends on `deepseek`).

### vLLM performance (measured 2026-11-30)

Through the private gateway from `personal-host` (streaming; single stream = decode tok/s after the first token, 1024
tokens; prefill = ~14k-token prompt with a random prefix; aggregate = 512 tokens per stream):

| Configuration | Single stream | Prefill | 4 streams | 8 streams | Model load |
|---|---|---|---|---|---|
| TP 4, `--cpu-offload-gb=48` (before) | 9.8 tok/s | 278 tok/s | 11.8 tok/s | — | ~13 min |
| TP 8, all weights in VRAM | 96 tok/s | 10.0k tok/s | 284 tok/s | 451 tok/s | ~13 min |
| TP 8 + DSpark (k=5), Engram `use_thp: true` | 179 tok/s | 10.2k tok/s | 352 tok/s | 488 tok/s | **57 min** |
| **TP 8 + DSpark (k=5), `use_thp: false` (current)** | **170 tok/s** | 9.6k tok/s | 371 tok/s | 518 tok/s | ~13 min cold, ~5 min warm |
| TP 8 + expert parallelism + DSpark | 146 tok/s | 10.5k tok/s | 354 tok/s | 508 tok/s | — |

- **CPU offload** was sized from the 475 GiB checkpoint, but only ~316 GiB reaches the GPUs (the Engram tables, 183 GiB,
  stay in host RAM; the DSpark `mtp.*` stages only load with speculative decoding); offloaded weights cross PCIe on every
  token.
- **DSpark** (`method: dspark`; `mtp` is rejected for V4.1) has a mean acceptance length of ~2.7. Adaptive verification
  fails at startup ("DeepseekV41IndexerBackend attention backend does not support" on-device trimming), so every block
  is verified.
- **Engram `use_thp: true`** makes vLLM evict the checkpoint from the page cache (twice), so the DSpark drafter re-read
  475 GiB from disk; with `false` the decode speed is within run-to-run noise and loading is 10x faster.
- **Expert parallelism** saves 11.6 GiB/GPU of weights but costs ~14% single-stream speed: not used.
- **Context window:** 262144 tokens on 8 GPUs (KV cache ~4M tokens, so all 8 sequences fit at full length; the DSA
  indexer adds a 4 GiB/GPU max-num-batched-tokens x max-model-len buffer), 65536 on 4 GPUs, where 256k would leave
  room for about one request. vLLM, the harness (`contextWindow`) and `configure_opencode.sh` all follow it.
- vLLM disables its custom all-reduce on more than two PCIe-only GPUs (no NVLink on RTX PRO 6000), so TP all-reduces
  go through NCCL.

### Use LiteLLM & the DeepSeek Harness from `personal-host` (private)

The reverse tunnels publish `litellm:4000` and `deepseek-harness:3080` on **loopback** of the always-on GCE VM
`personal-host` (the blog/edge VM). Nothing is exposed to the internet: use them from a shell on that VM, or
from your workstation through an SSH port-forward to it.

```bash
# On personal-host
curl -s http://127.0.0.1:4000/v1/models -H "Authorization: Bearer $LITELLM_MASTER_KEY"
curl -s http://127.0.0.1:3080/ >/dev/null && echo "harness up"
# From the workstation (harness UI http://127.0.0.1:3080, LiteLLM http://127.0.0.1:4000, profile switcher http://127.0.0.1:3090)
ssh -N -L 3080:127.0.0.1:3080 -L 4000:127.0.0.1:4000 -L 3090:127.0.0.1:3090 ubuntu@<vm-ip>
```

One-time setup:

```bash
# 1. personal-host: a no-shell `tunnel` user whose key may only open 127.0.0.1:4000, :3080 and :3090, plus the
#    gpulog (log stream) and gpubackup (LiteLLM database backups) users with the same key
python3 cloud/scripts/bootstrap_vm.py --host ubuntu@<vm-ip> --provider gce --deploy-pubkey-file ~/.ssh/blog_deploy.pub \
  --tunnel-pubkey-file ~/.ssh/gpu_tunnel_ed25519.pub --swap-gb 3 --backup-stack personal-blog
# 2. development/.env: ENABLE_REVERSE_TUNNELS=true, TUNNEL_SSH_HOST=<vm-ip>, TUNNEL_SSH_USER=tunnel,
#    TUNNEL_BIND_ADDRESS=127.0.0.1, TUNNEL_KNOWN_HOSTS="<vm-ip> ssh-ed25519 ..." ; then sync and deploy:
./development/scripts/setup.sh --provider=gcp
```

Both ports are closed while the GPU machine is stopped or preempted; autossh reconnects when it is back.

**OpenCode (local) on the gateway.** With the `ssh -L 4000:127.0.0.1:4000 ...` forward running,
`./development/scripts/configure_opencode.sh` adds the private model to `~/.config/opencode/opencode.json`
(OpenAI-compatible provider `litellm`, 8192 output, default model; the context window is read from the gateway: 262144
on 8 GPUs, 65536 on 4, so re-run it after `deploy.sh --gpus`) with the key in a mode-0600 file;
`--check` verifies the models and one tool call through the gateway. Then just run `opencode`.

**LiteLLM admin UI & database backups.** Open `http://127.0.0.1:4000/ui` (through the `-L 4000` forward) and sign in
as `admin` with `LITELLM_MASTER_KEY` (`grep '^LITELLM_MASTER_KEY=' development/.env`). The UI keeps its data in the
`litellm-db` Postgres on the VM's data disk (`/mnt/data/litellm-db/pgdata`), and `litellm-db-backup` dumps it once a
day: the newest 7 stay in `/mnt/data/litellm-db/backups`, and each one is pushed to personal-host, where the restricted
`gpubackup` user (`bootstrap_vm.py --tunnel-pubkey-file`; it can only `put`, `get` the newest, or `list`) keeps the newest
14 in `/var/backups/gpu-dev/litellm/` (readable by the `adm` group). A replaced VM starts with an empty disk: `litellm-db`
then fetches the newest backup from personal-host and loads it in one transaction before it accepts connections, so
at most a day of UI changes and spend logs is lost. If personal-host cannot be reached it retries (the container restarts
and starts the initialization over) instead of starting empty; with no backup there yet, or with tunnels disabled,
it starts empty. To go back to an older backup, copy it on personal-host to a newer name so it becomes the newest
(`sudo -u gpubackup cp <file> /var/backups/gpu-dev/litellm/litellm-<later UTC time>.sql.gz`): the next start on an
empty disk loads it.

**Harness login (passwordless).** Open `http://127.0.0.1:3080/` (on personal-host, or through
`ssh -N -L 3080:127.0.0.1:3080 ubuntu@<vm-ip>`) and you land in the UI; `/login` is an alias. The only gate is SSH:
the port exists only on loopback (the GPU VM and, through the reverse tunnel, personal-host). Behind it: dsh mints a
random launch token per process that sets a signed session cookie (30 days; the signing secret persists in
`dsh-home/.credentials.yaml`, so restarts keep you logged in). The Caddy front in the harness container captures the
token at startup and redirects any visit to `/` without a session to it; everything else is proxied to dsh (HTTP and
WebSocket), still guarded by its cookie. New chats use the `litellm` route (the private gateway) by default: the
container writes it as the home-level dsh patch (`dsh-home/cordis.patch.yml`), and every deploy checks one answer
through it (dsh -> LiteLLM -> vLLM).

### Update Secrets / Tunnel Settings & Redeploy Stack
```bash
# Edit development/.env, sync to GitHub via `gh`, and trigger deploy-gpu-machine.yml:
./development/scripts/setup.sh --provider=gcp --sync-github-only --trigger-deploy
```

### Plan / Update Infrastructure Changes
```bash
./development/scripts/deploy.sh --provider=gcp --plan
./development/scripts/deploy.sh --provider=gcp --apply
```

### Cleanly Remove the Runner & Full Teardown (`--destroy`)
> **Warning:** The ephemeral `3000 GB` Hyperdisk (`auto_delete = true`) is deleted automatically when the VM is destroyed, whereas the regional GCS cache bucket (`google_storage_bucket.gpu_cache`) defaults to `cache_bucket_force_destroy = false` so cached Hugging Face weights and stack configs are not accidentally lost. Empty or delete `gs://<cache-bucket>` first (or pass `-var="cache_bucket_force_destroy=true"` to Terraform) if you want zero GCS storage billing after `deploy.sh --destroy`.

```bash
# 1. Unregister matching runner(s) via GitHub API (zero SSH)
./development/scripts/setup.sh --provider=gcp --remove

# 2. Destroy Terraform-managed GCP resources (Regional MIG, template, GCS bucket if empty, Secret Manager secret, VPC/NAT)
./development/scripts/deploy.sh --provider=gcp --destroy
```

---

## CLI Reference

### 1. [`deploy.sh`](./scripts/deploy.sh) — Machine Creation & Infrastructure

| Flag | Description |
| :--- | :--- |
| `--provider=<gcp\|azure\|on-prem>` | **(Required)** Target infrastructure folder under `development/infra/<provider>`. |
| `--apply` | Initialize and apply Terraform (default action). |
| `--plan` | Initialize and run `terraform plan` without applying. |
| `--validate` | Run `terraform init -backend=false` and `terraform validate`. |
| `--destroy` | Destroy Terraform-managed resources for the selected provider. |
| `--loop=<minutes>` | Retry `apply` every `<minutes>` minutes until live capacity succeeds (also accepts `--loop <min>` or `loop=<min>`). |
| `--dry-run` | Print resolved settings, API calls, and Terraform commands without executing. |
| `--env-file=<path>` | Path to `.env` file (default: `development/.env`). |
| `--project=<id>` | Override active `gcloud config` project (`gcp` only). |
| `--adc` / `--gcloud-token` | Force ADC or `gcloud` CLI token (auto-selects ADC for `*@google.com` CBA accounts and `gcloud` token otherwise). |
| `--region=<region>` | Target cloud region override (default: `REGION` in `.env`, `terraform.tfvars`, or `europe-west4`). |
| `--zones=z1,z2,...` | Comma-separated zones within `--region` for the multi-zone Regional MIG (default: `ZONES` in `.env`, or all GPU-capable zones in `--region`). |
| `--zone=<zone>` | Single-zone override (narrows `zones` to `[ZONE]` and derives `--region` from `${ZONE%-*}` if `--region` is omitted). |
| `--cache-bucket=<name>` | Optional same-region GCS cache bucket name override (default: `CACHE_BUCKET_NAME` in `.env`, or `<project_id>-<name_prefix>-cache-<region>`). |
| `--regions=r1,r2,...` | Comma-separated list of regions to cycle through for GPU capacity (`gcp`; each region spans all its GPU-capable zones). |
| `--cycle-regions` | Cycle through all GPU-capable regions until capacity is found (`gcp`; each region spans all its GPU-capable zones). |
| `--machine-type=<type>` | Override GPU VM machine type (default: `g4-standard-192`). |
| `--name-prefix=<prefix>` | Override resource prefix (default: `dev-gpu`). |
| `--spot` | **(Default)** Provision the GPU VM in the MIG as a Spot VM (`use_spot = true`). |
| `--no-spot`, `--standard` | Provision the GPU VM in the MIG as a Standard on-demand VM (`use_spot = false`). |
| `--use-default-vpc` / `--no-use-default-vpc` | Attach the MIG to the existing `default` VPC (`use_default_vpc = true`) or create a dedicated custom VPC (default; alias `--custom-vpc`). |
| `--default-vpc-name=<name>` | Existing VPC name when `--use-default-vpc` is set (default: `default`). |
| `--ssh-proxy-cidrs=c1,c2,...` | Proxy CIDRs allowed on TCP `22` for optional debugging (default: `35.235.240.0/20`). |
| `--ssh-hostname-template=<tpl>` | Optional SSH relay hostname template (`{instance}`, `{zone}`, `{project}`). |
| `--force-move` | Allow moving to another region even if a Regional MIG already exists in Terraform state. |
| `--no-stage-terminated` | Destroy pending MIG and exit 1 on stockout (default when `--loop` is set). |
| `--stage-terminated` | Keep MIG active on the final candidate on stockout (even when `--loop` is set). |
| `--auto-approve` / `--no-auto-approve` | Control `-auto-approve` on `terraform apply` / `destroy` (default: `--auto-approve`). |
| `--repo=<owner/repo>` | GitHub repository to register the runner against (default: `GITHUB_REPO` in `.env`). |
| `--runner-name=<name>` | Self-hosted runner name stored in Secret Manager (default: `RUNNER_NAME` in `.env`, else `<provider>-gpu-runner`). |
| `--runner-labels=l1,l2,...` | Comma-separated runner labels (default: `self-hosted,linux,x64,<GPU_RUNNER>`). |
| `--runner-user=<user>` | Non-root OS user created on the VM for the runner service (default: `github-runner`). |

### 2. [`setup.sh`](./scripts/setup.sh) — `development/.env` GitHub Sync & Runner Lifecycle

| Flag | Description |
| :--- | :--- |
| `--provider=<gcp\|azure\|on-prem>` | **(Required)** Target provider (`gcp` is 100% SSH-free unless `--host` is set; `azure`/`on-prem` use SSH). |
| `--env-file=<path>` | Path to `.env` configuration file (default: `development/.env`). |
| `--project=<id>` / `--region=<region>` / `--zone=<zone>` | GCP project, region (preferred for Regional MIG), and optional zonal fallback overrides for `--status` MIG inspection. |
| `--mig=<name>` / `--name-prefix=<prefix>` | GCP MIG name override (default: `<prefix>-mig`) and prefix override (default: `dev-gpu`) for `--status`. |
| `--host=<user@host>` / `--ssh-key=<path>` / `--known-hosts=<path>` | Explicit SSH target & key overrides (enables SSH runner setup for `azure`, `on-prem`, or custom hosts). |
| `--repo=<owner/repo>` | GitHub repository override (default: `GITHUB_REPO` in `.env`, else `vitorecomp/personal-infra`). |
| `--github-env=<name>` | GitHub Environment name for stack secrets & variables (default: `gpu`). |
| `--token=<token>` / `--pat=<pat>` | Explicit runner token or Fine-Grained PAT (SSH mode; auto-minted via `gh api` when omitted). |
| `--name=<name>` | Runner name in GitHub (default: `RUNNER_NAME` in `.env`, else `<provider>-gpu-runner`). |
| `--labels=l1,l2,...` | Comma-separated runner labels (default: `self-hosted,linux,x64,<GPU_RUNNER>`). |
| `--runner-user=<user>` / `--runner-dir=<dir>` / `--work-dir=<dir>` | Remote OS user (`github-runner`), install path (`/opt/actions-runner`), and work directory (`_work`) in SSH mode. |
| `--sync-github-only` | Only sync `development/.env` variables/secrets to GitHub via `gh`. |
| `--skip-github-sync` | Skip `gh variable/secret set` (SSH mode: only configure the remote runner). |
| `--trigger-deploy` | Dispatch `gh workflow run deploy-gpu-machine.yml` after setup finishes (or set `TRIGGER_DEPLOY=true` in `.env`). |
| `--status` | **GCP:** query `gh api` runners & Regional MIG instances (`--region=<region>`, zero SSH). **SSH mode:** check remote `systemd` service. |
| `--remove` | **GCP:** unregister matching runner(s) via `gh api` (zero SSH). **SSH mode:** stop & remove remote service. |
| `--dry-run` | Print resolved `gh` / API / SSH steps without mutating anything. |

### 3. [`deploy_gpu_stack.sh`](./scripts/deploy_gpu_stack.sh) — GPU Podman Stack Deployer

| Flag | Description |
| :--- | :--- |
| `--target-mode=<auto\|controller-ssh\|ssh\|local>` | Execution mode (default: `auto` → uses `local` on the GCP Regional MIG runner, or `ssh` if `GPU_SSH_HOST` is set; `.env.example` sets `GPU_TARGET_MODE=local`). |
| `--ssh-host=<user@host>` | Target SSH host when `--target-mode=ssh` (or env `GPU_SSH_HOST`). |
| `--stack-dir=<path>` | Destination stack directory on the GPU VM (default: `/mnt/data/stacks/gpu-dev-machine`). |
| `--wait-timeout=<seconds>` | Max seconds to wait for SSH in `controller-ssh` mode (default: `600`). |
| `--dry-run` | Print resolved target mode, synced env key names (never values), and compose commands (including post-deploy `gpu-gcs-sync --fast`) without mutating state. |
| `--no-wait-for-model` | Finish once the containers run (env `WAIT_FOR_MODEL=false`; workflow input `wait_for_model`). By default the deploy waits for `vllm-server` `/health`, fails fast with the root-cause log lines if it restarts or exits, and ends with one chat request through LiteLLM. After starting containers, `deploy_gpu_stack.sh` also runs `sudo /usr/local/bin/gpu-gcs-sync --fast` (when present) to persist the stack config to GCS immediately. |
| `--model-timeout=<seconds>` | Max wait for the model (default `10800`, repo variable `MODEL_READY_TIMEOUT_SEC`): a first start downloads ~475 GiB and loads it. |

#### What the deploy takes care of on the GPU host (found on a full-size replica, 2026-11-27)

| Symptom | Cause | Handling |
| :--- | :--- | :--- |
| `unresolvable CDI devices nvidia.com/gpu=all` | Podman 4.9 reads CDI specs only up to 0.6.0; `nvidia-ctk` writes 0.7.0 | spec rewritten as 0.6.0 (drops the render-node `additionalGids`) |
| tunnels log `connect_to litellm: unknown host`; LiteLLM cannot reach `vllm-server` | Podman 4.9's CNI fallback has no DNS | `netavark` + `aardvark-dns` (`containers.conf.d`) |
| model load ~80 min, disk at its IOPS cap with ~20 KiB reads | mmap page faults with the default 128 KiB readahead | 16 MiB readahead on the data disk (4.7x faster) |
| `ThreadPoolBuildError ... Resource temporarily unavailable` right after loading | 4 TP workers x 192 vCPUs over Podman's 2048-task limit | `pids_limit = 65536` + `RAYON_NUM_THREADS=16` |
| `block_kv == 32 or block_kv == 64` assert during CUDA graph capture | vLLM 0.33 used 128-token blocks for the DeepSeek-V4.1 indexer on SM120 (RTX PRO 6000) | `vllm/vllm-openai:v0.34.0` |
| `podman stop` takes minutes; old container revived after a recreate | a killed vLLM frees ~200 GiB of pinned memory slowly (28 min while the download saturated the disk) | wait out stops; converge from a clean teardown if compose config hashes differ |
| every start recompiles kernels | JIT caches in the container (CuTe-DSL's could not be created) | caches persisted in `/mnt/data/vllm-cache` (and in the GCS cache bucket) |
| `vllm-server` stays `unhealthy` although `/health` answers 200 | podman-compose 1.0.6 joins exec-form (`["CMD", ...]`) healthchecks into one `/bin/sh -c` string with broken quoting (`Syntax error: word unexpected`) | healthchecks with shell metacharacters use `CMD-SHELL`; the deploy prints podman's last check output when they disagree |
| chat check crashed on `message.content: null` | DeepSeek V4.1 can spend a small `max_tokens` budget on reasoning only | 256-token budget; any completion counts, `finish_reason` reported |

The ephemeral data disk is provisioned on each VM boot at **8,000 IOPS / 750 MiB/s** (`data_disk_iops` / `data_disk_throughput_mbps`; the old 3,060 / 200 capped a cold load at ~40 min, 4,000 IOPS measured 357 MB/s ≈ 20 min, 8,000 targets ~11 min; ≈ US$51/month pro-rated while the VM is running above the free 3,000 IOPS / 140 MiB/s in europe-west4). Because the Regional MIG deletes the ephemeral Hyperdisk with the VM (`auto_delete = true`), each new instance template revision automatically provisions a fresh disk with these performance settings.
