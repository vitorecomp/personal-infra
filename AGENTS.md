# AGENTS.md

Instructions and context for AI coding agents working in `personal-infra`.

## Project Overview

`personal-infra` is the central automation repository responsible for provisioning, configuring, and maintaining all personal infrastructure for `vitorecomp`.

The repository is organized into five top-level domains:

1. **`cloud/`** — `nobuffer-site` + `personal-portifolio` on Vercel (Git integration on their repos); `personal-blog` (Ghost + local MySQL) on the GCE free-tier e2-micro VM `personal-host` behind a shared Caddy (`cloud/edge`); `taiga` on Cloud Run free tier (built and deployed from GitHub Actions by `cloud/taiga/deploy-cloudrun.sh` as `github-deployer` via Workload Identity Federation, database on Neon Postgres 15, media in GCS). The VM never builds images: the Ghost image is built in CI and pulled from GHCR. Terraform in `cloud/infra/envs/{gcp-taiga,oci-blog}` is applied from a workstation, never in CI (`documentation/vm-provisioning.md`); `oci-blog` is a spare OCI A1 VM still being acquired by `tf_apply_retry.sh`, run every 10 min by the `oci-blog-retry.service` unit on the VM (`documentation/vm-provisioning.md`). DNS is on Cloudflare. `cloud/gpu-watch` (also on `personal-host`, deployed by `deploy-gpu-watch.yml` in `blog-prod`) posts ntfy notifications (`NTFY_CHANNEL`) when the GPU dev machine goes DOWN / comes UP / DeepSeek is READY, by probing its reverse tunnels on the VM's loopback. Project management moved from Taiga to Plane Cloud (workspace `PLANE_WORKSPACE_SLUG`, `PLANE_TOKEN` in the root `.env`) with `workspace/scripts/migrate_taiga_to_plane.py` on 2026-12-02; the Taiga deploy stays until the user asks to remove it.
2. **`development/`** — GPU development machine provisioning across `infra/{gcp,azure,on-prem}` via `development/scripts/deploy.sh` (starting with a zero-SSH GCP Stateless Multi-Zone Regional Managed Instance Group `dev-gpu-mig` with `ANY` target shape, `allow_changing_zone = "YES"` and opt-in autohealing via `--autohealing` on the `gpu-health` host probe, `--spot` / `--no-spot`, `--use-default-vpc`, `--zones`, `--cache-bucket`, same-region GCS cache bucket `<project>-<prefix>-cache-<region>`, Secret Manager runner bootstrap, and ephemeral 3 TB Hyperdisk in `development/infra/gcp`) and `development/scripts/setup.sh` (local `gh` variable/secret sync + runner & Regional MIG status/removal via `gh api` / `gcloud --region` on GCP; SSH runner setup for Azure/on-prem).
3. **`home-server/`** — Home server workloads, self-hosted services, networking, and maintenance _(specification pending)_.
4. **`linux/`** — Linux system bootstrap, package installation, dotfiles, and OS configuration _(specification pending)_.
5. **`workspace/`** — Local `~/workspace` directory orchestration and GitHub repository synchronization.

> **Note for Agents:** `home-server/` and `linux/` will be specified incrementally by the user. Do not invent or scaffold opinionated tooling (e.g., Ansible, Nix, Docker Compose) inside those directories until the user defines the requirements for each domain.

---

## Current Repository Layout

```text
personal-infra/
├── README.md
├── AGENTS.md
├── LICENSE
├── .env.example                            # Template for gitignored root `.env` (private domains, emails, project/bucket IDs, Plane token, ntfy topic)
├── documentation/
│   ├── README.md                           # Documentation index
│   ├── cloud-architecture.md               # Vercel, the GCE VM + edge Caddy, Taiga on Cloud Run + Neon, deploys & backups
│   ├── pipeline-setup.md                   # GitHub Actions, SSH deploys & secrets/variables guide
│   ├── migration-runbook.md                # History: the 2026-11 move off the legacy GCP stack (completed)
│   ├── vm-provisioning.md                  # Manual Terraform runbook for the VM roots
│   ├── backup-restore.md                   # restic backups of the compose stacks (GCS bucket) & restores
│   └── workspace-setup.md                  # Local ~/workspace inventory & sync documentation
├── .agents/skills/
│   └── taiga/
│       ├── SKILL.md                        # Agent skill definition for Taiga REST API management
│       ├── .env.example                    # Template for the gitignored .env (TAIGA_URL, admin user/password; mode 0600)
│       └── scripts/
│           └── taiga_cli.py                # Canonical CLI for Taiga projects, sprints, stories, tasks, issues & wiki
├── .github/workflows/
│   ├── ci.yml                              # Secret scan, Python syntax/dry-run checks, Terraform fmt/validate (no apply), compose/Caddy validation
│   ├── deploy-blog.yml                     # Runner builds Ghost -> GHCR; SSH: edge + blog pull/restart on the GCP VM
│   ├── deploy-taiga.yml                    # Runner (WIF): Taiga build/migrate/Cloud Run; SSH: edge + Taiga backup .env
│   ├── deploy-gpu-watch.yml                # SSH (env blog-prod): gpu-watch stack on the GCP VM (+ NTFY_CHANNEL into its .env)
│   ├── deploy-gpu-machine.yml              # Self-hosted runner (vars.GPU_RUNNER, env gpu): deploys gpu-dev-machine via podman-compose
│   └── update-repo-stats.yml               # Scheduled/manual sync of repo_stats.json
├── mise.toml                               # Workstation tool pins (terraform)
├── cloud/                                  # Cloud infrastructure and deployment automation
│   ├── edge/                               # Shared Caddy (TLS + routing) for every stack on the GCP VM
│   ├── gpu-watch/                          # ntfy DOWN/UP/READY notifications for the GPU dev machine (stdlib Python, network_mode: host, probes 127.0.0.1:4000/3090)
│   ├── infra/
│   │   ├── modules/gce-vm/                 # GCE VM + dedicated VPC/firewall + static IP + runtime SA
│   │   ├── modules/oci-vm/                 # OCI A1 VM + VCN/security list + reserved IP
│   │   ├── envs/gcp-taiga/                 # VM + Taiga Cloud Run/AR/secrets/media bucket + backup bucket (var.project_id); applied by hand
│   │   └── envs/oci-blog/                  # Spare OCI A1 VM (capacity retry loop); applied by hand, not used yet
│   ├── nobuffer-site/                      # The site itself deploys to Vercel from its own repo
│   │   └── maintenance/                    # Containerized static maintenance page
│   ├── personal-blog/
│   │   ├── compose.yml                     # Ghost (CI-built image from GHCR, digest in GHOST_IMAGE) + local MySQL 8.0; joins the edge network
│   │   └── .env.example, stack.json        # VM .env template & deploy/backup metadata
│   ├── taiga/
│   │   ├── Dockerfile                      # taiga-front + taiga-back (pinned 6.10.3 / 6.10.2) + nginx container
│   │   ├── nginx.conf                      # Nginx gateway routing /, /api, /admin, /static, /media on :8080
│   │   ├── docker-entrypoint.sh            # Idempotent DB migrations, template load & superuser seed
│   │   ├── deploy-cloudrun.sh, cloudrun.env # CI runner: build -> Artifact Registry -> migrations -> Cloud Run (Neon DB; GCS media)
│   │   ├── .env.example, stack.json        # VM .env template & deploy/backup metadata
│   │   └── compose.local.yml               # Local dev compose stack (127.0.0.1:8080)
│   └── scripts/
│       ├── sync_github_secrets.py          # Syncs private domains, emails & GCP IDs from root `.env` to GitHub Secrets via `gh`
│       ├── bootstrap_vm.py                 # Idempotent host setup over SSH (Docker, deploy user, swap, sshd, firewall, backup timers, optional GPU reverse-tunnel user + append-only `gpulog` sink in /var/log/gpu-dev with hourly logrotate + `gpubackup` put/get/list store in /var/backups/gpu-dev)
│       ├── deploy_stack.py                 # rsync + remote .env preflight + compose pull/up --wait (never builds) + HTTPS check (CI & local)
│       ├── backup_stack.py                 # Runs on the VM: DB dump + volumes -> restic in gs://$BACKUP_BUCKET
│       ├── tf_apply_retry.sh               # Retries plan+apply on OCI 'Out of host capacity' (refuses destructive plans)
│       ├── seed_ghost_admin.py             # Idempotently seeds/verifies the Ghost owner (--connect-ip/--insecure for VMs)
│       ├── seed_taiga_admin.py             # Idempotently verifies Taiga API & admin login (--connect-ip/--insecure for VMs)
│       └── configure_ai_spend_cap.py       # Idempotently configures GCP Cloud Billing Spend Cap budgets for AI services
├── development/                            # Cloud & on-prem GPU development machine provisioning & Podman stack
│   ├── README.md, .env.example             # Full GPU workflow runbook & template for gitignored `development/.env`
│   ├── gpu-dev-machine/                    # Podman + podman-compose stack (vllm-server DeepSeek-V4.1-Flash, litellm + litellm-db, deepseek-harness, image-server, gpu-switcher, tunnels, log-shipper)
│   │   ├── litellm-db/                     # Postgres for LiteLLM's admin UI: daily pg_dump to /mnt/data + personal-host (gpubackup), restored from there on a fresh disk
│   │   ├── profiles.json                   # Deployment profiles: DeepSeek only (vLLM 0.95) or + Qwen-Image-2.1-Turbo / FLUX.2-klein-9B / Krea 2 Turbo (vLLM 0.70, 8 GPUs)
│   │   ├── image-server/                   # vllm-omni entrypoint: serves the effective profile's image model (read at start) or idles
│   │   ├── switcher/                       # Private profile switcher UI + JSON API (stdlib Python; :3090 via the third reverse tunnel)
│   │   └── host/gpu-profile.sh             # Host applier (/usr/local/bin/gpu-profile, gpu-profile.path): applies switcher requests under the stack lock
│   ├── infra/
│   │   ├── gcp/                            # GCP Terraform: Stateless Multi-Zone Regional MIG (Spot/Standard, custom/default VPC) + Same-Region GCS Cache Bucket + Secret Manager runner bootstrap + ephemeral 3 TB Hyperdisk
│   │   ├── azure/                          # (Planned) Azure GPU VM infrastructure
│   │   └── on-prem/                        # (Planned) On-prem GPU host configuration
│   └── scripts/
│       ├── deploy.sh                       # Unified machine provisioning entrypoint across GCP, Azure, and on-prem (--gpus=4|8, --spot/--no-spot, --use-default-vpc, --zones, --cache-bucket, --loop, --cycle-regions)
│       ├── setup.sh                        # Syncs `development/.env` to GitHub via `gh` (zero-SSH on GCP incl. Regional MIG `--status`; SSH runner setup for azure/on-prem)
│       ├── change_region.sh                # Moves the Regional MIG + its regional cache bucket to another region, copying the cache (boot hook last)
│       ├── configure_opencode.sh           # Points local OpenCode at the gateway (ssh -L :4000; key in a 0600 file referenced as {file:...})
│       ├── gpu_notebook.sh, gpu_models.ipynb # Workstation notebook: every model's features through LiteLLM (+ profile switches via :3090); uv, nothing installed
│       └── deploy_gpu_stack.sh             # Runner-side deploy: host prep, GCS restore, gpu-gcs-sync, podman-compose, publishes the failsafe boot hook (CI, local, `--resume` at boot)
├── home-server/                            # (Planned) Home server setup and maintenance
├── linux/                                  # (Planned) Linux workstation/system configuration
└── workspace/                              # Local repository management
    ├── documentation/
    │   └── repo_stats.json                 # Source-of-truth repo inventory & folder mapping (alphabetical JSON)
    └── scripts/
        ├── update_repo_stats.py            # Syncs GitHub repo metadata into repo_stats.json
        ├── sync_workspace_repos.py         # Moves/clones repos into ~/workspace/<folder>/<name>
        ├── validate_repos_pushed.py        # Validates whether git repos in a folder are clean and pushed
        ├── scan_repo_secrets.py            # Scans repos/history for leaked keys/secrets & installs pre-commit hook
        ├── workspace_envs.sh               # Isolated workspace/.venv wrapper entrypoint for backup/restore (--backup default, --restore)
        ├── backup_workspace_envs.py        # Backs up ~/workspace .env files to gitignored mode-0600 zip and/or Bitwarden
        ├── restore_workspace_envs.py       # Safely restores ~/workspace .env files from zip or Bitwarden (mode 0600)
        ├── enroll_taiga_projects.py        # Idempotently enrolls GitHub repos from repo_stats.json as Taiga projects
        ├── migrate_taiga_to_plane.py       # Idempotent Taiga -> Plane migration (projects, sprints->cycles, stories, tasks->sub-items; external_source=taiga)
        └── taiga_cli.py                    # Wrapper CLI delegating to .agents/skills/taiga/scripts/taiga_cli.py
```

---

## Engineering Conventions & Guardrails

### 1. Idempotency & Safety First
- Every script, playbook, or provisioning command must be **idempotent**—running it multiple times must converge on the same state without duplicating resources or corrupting local changes.
- Any script that mutates the filesystem, system packages, network state, or external infrastructure **must** support a `--dry-run` flag (or equivalent plan/check mode).
- Always test state-changing scripts with `--dry-run` before running them for real.

### 2. Preserve User-Curated State
- When updating partially automated data files (such as `workspace/documentation/repo_stats.json`), never overwrite manual fields (`folder`, `is_custom`, `is_template`); entries in `repo_stats.json` are sorted alphabetically by repository name with stable fields separating `last_updated` from `folder` to avoid Git merge conflicts.
- When moving or syncing local directories (such as `~/workspace`), never delete or overwrite existing repositories or untracked local folders that are omitted from configuration.

### 3. Secrets & Credentials
- **Never** hardcode or commit API tokens, SSH keys, passwords, `.env` files, `.tfvars` files, `.tfstate` files, or sensitive host/IP details.
- Read credentials exclusively from environment variables (e.g., `GITHUB_TOKEN`, `METRICS_TOKEN`, `DEPLOY_HOST`, `TAIGA_ADMIN_PASSWORD`), gitignored `.env` files such as `.agents/skills/taiga/.env`, or external secret stores (Secret Manager), with graceful fallbacks when unauthenticated execution is possible.

### 4. Terraform & VM Stacks
- **Never add a CI workflow that runs `terraform plan/apply`** or stores cloud keys in GitHub (CI reaches GCP only through Workload Identity Federation as `github-deployer`, limited to this repo on `main` in `taiga-prod`); VM roots are applied by hand (`documentation/vm-provisioning.md`), CI only runs `fmt`/`validate`. Keep `prevent_destroy`, `deletion_protection` and the image `ignore_changes` guards.
- Compose stacks: only Caddy publishes ports; every volume has an explicit `name:`; never `docker compose down -v`; pin image tags.
- VM app secrets live only in `/opt/stacks/<stack>/.env` (mode 0600). CI writes only the keys it passes with `deploy_stack.py --sync-env` (`GHOST_IMAGE`, Taiga's `TAIGA_DB_*`); the preflight prints key names, never values. Add new keys to `.env.example` (`__generate__` / `__required__` placeholders).
- New or renamed scripts in `cloud/scripts/` need a matching `--dry-run` line in `.github/workflows/ci.yml`.
- `cloud/gpu-watch` must keep working without credentials: it probes only the unauthenticated LiteLLM liveliness and switcher state endpoints on the VM loopback. Never give it the LiteLLM key, never publish a port for it, and never log the ntfy topic.
- GPU deployment profiles: add or change a profile only in `development/gpu-dev-machine/profiles.json` (vLLM share + image model + vllm-omni flags). The switcher UI may only name a profile from it; `gpu-profile apply` and pipeline deploys share the stack lock (`/mnt/data/gpu-profile/.lock`). Image routes in LiteLLM stay `openai/` models: diffusion settings travel in `extra_body`.
- LiteLLM's database (`litellm-db`): its data lives only on the GPU VM's data disk plus the daily dumps on personal-host (`gpubackup`, newest 14). A fresh `litellm-db` must restore from there or retry; it must never start empty while the backup host is unreachable (the next daily push would rotate out good dumps). Its password is derived from `LITELLM_MASTER_KEY` in `deploy_gpu_stack.sh`: never add a separate secret for it.
- GPU VM (`development/infra/gcp/main.tf` startup script): it only brings the machine up and makes the runner operational (health probe, data disk, runner user/packages, NVIDIA driver, runner, and the generic failsafe boot hook). Everything else (Podman/CDI setup, GCS restore + sync, the stack, `log-shipper`) belongs in `development/scripts/deploy_gpu_stack.sh`, so stack or model changes ship through the pipeline and never need `deploy.sh` (a template change replaces the VM).

### 5. Code Style & Dependencies
- **Python**: Target Python 3.10+ using standard library modules (`pathlib`, `argparse`, `csv`, `json`, `subprocess`, `urllib.request`, `concurrent.futures`) whenever possible to keep bootstrap scripts zero-dependency. Use type annotations on all function signatures.
- **Paths**: Resolve paths relative to script locations (`Path(__file__).resolve()`) rather than relying on the caller's working directory, and allow CLI overrides via `argparse`.

### 6. Documentation Hygiene
- When a new domain folder (`cloud/`, `development/`, `home-server/`, `linux/`, `workspace/`) is populated or updated, update both `README.md` and `AGENTS.md` with its architecture, entrypoints, and verification commands.

---

## Common Commands

```bash
python3 cloud/scripts/configure_ai_spend_cap.py <project_id> --amount 1200 --services all --dry-run

# Spend caps and VM stacks (Terraform is applied from a workstation, never in CI: documentation/vm-provisioning.md)
python3 cloud/scripts/sync_github_secrets.py --dry-run
python3 cloud/scripts/configure_ai_spend_cap.py <project_id> --amount 1200 --services all --dry-run
python3 cloud/scripts/bootstrap_vm.py --host ubuntu@<ip> --provider oracle --deploy-pubkey-file ~/.ssh/blog_deploy.pub --backup-stack personal-blog --dry-run
python3 cloud/scripts/bootstrap_vm.py --host ubuntu@<ip> --provider gce --deploy-pubkey-file ~/.ssh/taiga_deploy.pub --swap-gb 3 --backup-stack taiga --check
python3 cloud/scripts/deploy_stack.py --stack personal-blog --host deploy@<ip> --dry-run
python3 cloud/scripts/deploy_stack.py --stack taiga --host deploy@<ip> --dry-run   # VM side only (.env for backups); Cloud Run deploys run in CI
TAIGA_DB_HOST=x TAIGA_DB_USER=x TAIGA_DB_PASSWORD=x TAIGA_ADMIN_PASSWORD=x cloud/taiga/deploy-cloudrun.sh --dry-run
python3 cloud/scripts/backup_stack.py --stack-dir cloud/taiga --dry-run
python3 cloud/scripts/deploy_stack.py --stack gpu-watch --host deploy@<ip> --identity-file ~/.ssh/blog_deploy --init-env --sync-env NTFY_CHANNEL --dry-run
python3 cloud/gpu-watch/gpu_watch.py --once   # needs ssh -L 4000 + -L 3090 to personal-host (or run it inside the container)
cloud/scripts/tf_apply_retry.sh --env oci-blog --dry-run
docker compose -f cloud/personal-blog/compose.yml --env-file cloud/personal-blog/.env.example config -q
terraform -chdir=cloud/infra/envs/gcp-taiga init -backend=false && terraform -chdir=cloud/infra/envs/gcp-taiga validate
terraform -chdir=development/infra/gcp init -backend=false && terraform -chdir=development/infra/gcp validate
./development/scripts/deploy.sh --provider=gcp --loop=5 --dry-run
./development/scripts/deploy.sh --provider=gcp --no-spot --use-default-vpc --dry-run
./development/scripts/deploy.sh --provider=gcp --gpus=8 --dry-run   # g4-standard-384; the stack sets vLLM's TP from the GPU count; later runs keep the deployed machine type
./development/scripts/deploy.sh --provider=gcp --region=europe-west2 --zones=europe-west2-b,europe-west2-c --dry-run
./development/scripts/setup.sh --provider=gcp --dry-run
./development/scripts/setup.sh --provider=gcp --status --dry-run
LITELLM_MASTER_KEY=x ./development/scripts/deploy_gpu_stack.sh --dry-run
./development/scripts/change_region.sh --to=europe-west4 --dry-run   # never plain deploy.sh --region: the cache bucket is region-bound


# Refresh GitHub repository metadata in repo_stats.json
python3 workspace/scripts/update_repo_stats.py

# Preview ~/workspace organization and cloning (safe, read-only)
python3 workspace/scripts/sync_workspace_repos.py --dry-run

# Apply ~/workspace organization and clone missing assigned repositories
python3 workspace/scripts/sync_workspace_repos.py --jobs 4

# Validate whether all git repositories in ~/workspace (or a specific folder) are clean and pushed
python3 workspace/scripts/validate_repos_pushed.py
python3 workspace/scripts/validate_repos_pushed.py personal

# Scan repository & git history for committed keys/secrets and install the pre-commit hook
python3 workspace/scripts/scan_repo_secrets.py --history
python3 workspace/scripts/scan_repo_secrets.py --install-hook --dry-run
python3 workspace/scripts/scan_repo_secrets.py --install-hook

# Preview, back up, list, or restore ~/workspace .env files via isolated workspace/.venv wrapper (--backup default, --restore to restore; or direct .py scripts)
./workspace/scripts/workspace_envs.sh --zip --dry-run
./workspace/scripts/workspace_envs.sh --backup --bitwarden --dry-run
./workspace/scripts/workspace_envs.sh --zip --bitwarden
./workspace/scripts/workspace_envs.sh --restore --zip --dry-run
./workspace/scripts/workspace_envs.sh --restore --bitwarden --dry-run
./workspace/scripts/workspace_envs.sh --restore --zip --list
./workspace/scripts/workspace_envs.sh --restore --bitwarden --existing-dirs-only

# Re-check / re-run the Taiga -> Plane migration (idempotent; PLANE_TOKEN + PLANE_WORKSPACE_SLUG in root .env)
python3 workspace/scripts/migrate_taiga_to_plane.py --dry-run

# Preview or enroll GitHub repositories from repo_stats.json as projects on Taiga
python3 workspace/scripts/enroll_taiga_projects.py --dry-run
TAIGA_ADMIN_PASSWORD=<password> python3 workspace/scripts/enroll_taiga_projects.py personal

# Point local OpenCode at the private LiteLLM gateway of the GPU dev machine (needs the ssh -L forward for --check)
./development/scripts/configure_opencode.sh --dry-run
./development/scripts/gpu_notebook.sh --dry-run   # needs ssh -L 4000 + -L 3090 to personal-host; --execute runs it headless (switches profiles)
./development/scripts/configure_opencode.sh --check

# Manage Taiga projects, sprints, user stories, tasks, issues, epics, and wiki pages via CLI
python3 workspace/scripts/taiga_cli.py projects list
python3 workspace/scripts/taiga_cli.py stories list personal-infra
python3 workspace/scripts/taiga_cli.py stories create personal-infra --subject "My Story" --points 3 --dry-run
```
