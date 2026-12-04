# Pipeline & CI/CD Setup

How changes reach production. Everything heavy (image builds) runs on GitHub-hosted runners, so the e2-micro VM
only does light SSH steps (rsync, `compose pull`/`up`). No cloud keys live in GitHub and no workflow reaches GCP:
Terraform runs only from a workstation ([vm-provisioning.md](./vm-provisioning.md)). (Taiga, with its Cloud Run
deploy and Workload Identity Federation, was removed on 2026-12-02; see git tag `taiga-final`.)

Because this repository is public, all private/personal identifiers (domains, emails, GCP project/bucket
names, and VM `known_hosts`) are stored as **GitHub Secrets** (masked as `***` in public workflow logs) and synced
from your gitignored root [`.env`](../.env.example) via [`cloud/scripts/sync_github_secrets.py`](../cloud/scripts/sync_github_secrets.py).

## 1. Flows

| What changes | Path to production |
| :--- | :--- |
| `vitorecomp/nobuffer-site`, `vitorecomp/personal-portifolio` | Vercel Git integration builds and deploys every push to the production branch. Nothing in this repo. |
| `vitorecomp/personal-blog` (Ghost theme/image) | Its `trigger-deploy.yml` sends `repository_dispatch: deploy-personal-blog` with `client_payload.sha` → [`deploy-blog.yml`](../.github/workflows/deploy-blog.yml) |
| `cloud/personal-blog/**`, `cloud/edge/**`, `cloud/scripts/{deploy_stack,backup_stack,seed_ghost_admin}.py`, the workflow | push to `main` → `deploy-blog.yml` |
| `cloud/gpu-watch/**`, `cloud/scripts/deploy_stack.py`, the workflow | push to `main` → [`deploy-gpu-watch.yml`](../.github/workflows/deploy-gpu-watch.yml) |
| `development/gpu-dev-machine/**`, `development/scripts/deploy_gpu_stack.sh`, the workflow | push to `main` (or manual dispatch) → [`deploy-gpu-machine.yml`](../.github/workflows/deploy-gpu-machine.yml) (self-hosted runner selected by repo variable `GPU_RUNNER`, environment `gpu`) |
| `cloud/infra/**`, `development/infra/**` | CI validates only; apply from workstation (`development/scripts/deploy.sh`) |

Every workflow that deploys to the VM shares the `deploy-gcp-vm` concurrency group (one VM); `deploy-blog.yml` also refreshes the edge stack.

## 2. Workflows

| Workflow | Purpose |
| :--- | :--- |
| [`ci.yml`](../.github/workflows/ci.yml) | Secret & personal-identifier scan (files + full history), Python syntax and `--dry-run` checks, gpu-watch `cargo fmt`/`clippy`/`test` + smoke runs, `terraform fmt -check` / `validate` for `gcp-taiga`, `oci-blog`, and `development/infra/gcp`, stack validation (`docker compose config`, `caddy validate`, `bash -n`). |
| [`deploy-blog.yml`](../.github/workflows/deploy-blog.yml) | **build** (runner): checks out `vitorecomp/personal-blog` at the dispatched SHA (default `main`), validates the theme, builds and pushes `ghcr.io/vitorecomp/personal-blog:<sha>`. **deploy** (SSH): `deploy_stack.py --stack edge --sync-env BLOG_DOMAIN,ACME_EMAIL`, then `--stack personal-blog --sync-env GHOST_IMAGE,STACK_DOMAIN` (digest-pinned image + domain into the VM `.env`, `compose pull` with a throwaway login using the job's `GITHUB_TOKEN`, `up --wait`, HTTPS check, Ghost owner check). |
| [`deploy-gpu-watch.yml`](../.github/workflows/deploy-gpu-watch.yml) | **build** (runner): `cargo fmt --check`, `clippy -D warnings`, `cargo test` (toolchain from `rust-toolchain.toml`), builds the static `scratch` image from `cloud/gpu-watch/Dockerfile` and pushes `ghcr.io/vitorecomp/gpu-watch:<sha>`. **deploy** (SSH, environment `blog-prod`): `deploy_stack.py --stack gpu-watch --init-env --sync-env GPU_WATCH_IMAGE[,NTFY_CHANNEL]` (`NTFY_CHANNEL` only when that secret is set, otherwise the topic already in the VM `.env` is kept); pulls with a throwaway login using the job's `GITHUB_TOKEN` and waits for the container healthcheck. |
| [`deploy-gpu-machine.yml`](../.github/workflows/deploy-gpu-machine.yml) | Runs on the self-hosted runner selected by `vars.GPU_RUNNER` (default `gcp-gpu`) in environment `gpu`: [`deploy_gpu_stack.sh`](../development/scripts/deploy_gpu_stack.sh) waits for Spot GPU VM SSH (`gpu-wait-ssh`), bootstraps Podman + NVIDIA CDI + `/mnt/data` storage if missing, syncs `development/gpu-dev-machine/`, writes `.env` (`0600`) + tunnel SSH key, and runs `podman-compose up -d --build`. |
| [`gpu-images.yml`](../.github/workflows/gpu-images.yml) | Builds the images the GPU machine builds for itself at boot (litellm, litellm-db, deepseek-harness, reverse-tunnel, log-shipper) and smoke-tests LiteLLM (`/health/liveliness` must answer 200) and the harness (`dsh web` must print its launch URL). Runs on changes to those dirs and weekly (base-image drift); pushes and deploys nothing. |
| [`update-repo-stats.yml`](../.github/workflows/update-repo-stats.yml) | Weekly refresh of `workspace/documentation/repo_stats.json`. |

## 3. Secrets and variables

Sync personal/private secrets from your gitignored root `.env`:

```bash
cp -n .env.example .env && chmod 600 .env
python3 cloud/scripts/sync_github_secrets.py --dry-run
python3 cloud/scripts/sync_github_secrets.py
```

| Where | Name | Kind | Purpose |
| :--- | :--- | :--- | :--- |
| Repository | `BLOG_DOMAIN`, `ACME_EMAIL`, `GCP_PROJECT_ID`, `GCP_REGION`, `BACKUP_BUCKET`, `ADMIN_NAME`, `BLOG_ADMIN_NAME`, `BLOG_TITLE`, `BLOG_THEME_NAME` | secret | Domains, Let's Encrypt email, GCP project/bucket identifiers, and blog customization (stored as Secrets so CI masks them in public logs; synced by `sync_github_secrets.py`) |
| Repository | `GPU_RUNNER` *(optional `GPU_RUNNER_LABELS`)* | variable | Selects which self-hosted runner executes `deploy-gpu-machine.yml` (`gcp-gpu`, `azure-gpu`, or `on-prem-gpu`; evaluated in `runs-on:`) |
| Repository | `BLOG_ADMIN_PASSWORD` | secret | Ghost owner login check after deploys |
| Repository | `METRICS_TOKEN` | secret | repo stats |
| `gpu` (branch `main` + reviewer `vitorecomp`) | `LITELLM_MASTER_KEY`, optional `HF_TOKEN`, `TUNNEL_SSH_PRIVATE_KEY`, `GPU_SSH_PRIVATE_KEY` | secret | LiteLLM/Harness API key, Hugging Face token, reverse-SSH private key, and non-GCP GPU SSH key (synced from gitignored `development/.env` via `gh` by `development/scripts/setup.sh`) |
| `gpu` | `ENABLE_REVERSE_TUNNELS`, `TUNNEL_SSH_USER`, `TUNNEL_SSH_PORT`, `TUNNEL_BIND_ADDRESS`, `REMOTE_LITELLM_PORT`, `REMOTE_HARNESS_PORT`, optional `GPU_TARGET_MODE` | variable | Reverse-tunnel destination/ports and runner target mode synced by `development/scripts/setup.sh` (model & CPU-offload settings live directly in `development/gpu-dev-machine/compose.yml`; full reference in [`development/README.md`](../development/README.md)) |
| `gpu` | `TUNNEL_SSH_HOST`, `TUNNEL_KNOWN_HOSTS` (+ per-tunnel / `GPU_SSH_*` hosts when set) | secret | Reverse-tunnel destination (`personal-host`, loopback-only listeners) and its pinned host key, masked in logs (synced by `setup.sh`) |
| `blog-prod` (branch `main` only) | `DEPLOY_HOST`, `DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS` | secret | VM address, the `deploy` user's key (`~/.ssh/blog_deploy`), and pinned VM host key; used by `deploy-blog.yml` and `deploy-gpu-watch.yml` |
| `blog-prod` | `DEPLOY_USER` | variable | `deploy` |
| `blog-prod` | `BLOG_ADMIN_EMAIL` | secret | Ghost owner email check |
| `blog-prod` | `NTFY_CHANNEL` | secret | ntfy topic of the GPU watch (`deploy-gpu-watch.yml` writes it into `/opt/stacks/gpu-watch/.env`; synced by `sync_github_secrets.py`) |
App secrets live only on the VM in `/opt/stacks/<stack>/.env` (mode 0600, created by `deploy_stack.py --init-env`, included in
the encrypted restic backups). The blog image is public-safe (Ghost + theme from a public repo); make the GHCR
package `personal-blog` public once (Package settings → Change visibility) so it never counts against the
private-package storage/transfer quota.

## 4. Local equivalents

```bash
python3 cloud/scripts/deploy_stack.py --stack edge --host deploy@<vm> --identity-file ~/.ssh/blog_deploy
# blog: restart on the image already in the VM .env (new images come from the workflow's build job)
python3 cloud/scripts/deploy_stack.py --stack personal-blog --host deploy@<vm> --identity-file ~/.ssh/blog_deploy --skip-pull
# GPU watch: restarts the image already in the VM .env (new images come from the workflow's build job); NTFY_CHANNEL from the root .env
python3 cloud/scripts/deploy_stack.py --stack gpu-watch --host deploy@<vm> --identity-file ~/.ssh/blog_deploy --init-env --sync-env NTFY_CHANNEL
```
