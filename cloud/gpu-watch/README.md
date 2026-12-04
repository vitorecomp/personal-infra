# gpu-watch

ntfy notifications for the GPU dev machine ([`development/`](../../development/README.md)), sent from
`personal-host`, the endpoint of the machine's reverse SSH tunnels. The watch has to live outside the
GPU VM, because it must keep running while that VM is preempted or being recreated.

A small Rust program ([`src/main.rs`](./src/main.rs): probes, ntfy, persistence;
[`src/watch.rs`](./src/watch.rs): the state machine and message texts, unit-tested) probes the tunnels
on the VM's loopback every 30 s, with no credentials:

| Probe | Meaning |
| :--- | :--- |
| `GET 127.0.0.1:4000/health/liveliness` (LiteLLM) | tunnel + gateway alive |
| `GET 127.0.0.1:3090/api/state` (profile switcher) | tunnel alive; `health.vllm`, effective profile, GPU count |

| State | When | Notification |
| :--- | :--- | :--- |
| **down** | no tunnel gets an HTTP answer for 4 probes in a row (~2 min) | `GPU dev machine is DOWN` (high priority), with how long it was up |
| **up** | a tunnel answers, DeepSeek not usable yet (2 probes) | `GPU dev machine is UP`, with how long it was down and what is missing (vLLM loading, gateway HTTP 500, ...) |
| **ready** | the LiteLLM gateway answers 200 **and** vLLM is healthy (2 probes) | `DeepSeek is READY` (time since it came up), or `READY again` after a reload |
| up for 30 min | still not ready (`GPU_WATCH_STUCK_AFTER`) | `DeepSeek is not READY` (high priority, once per UP period), with the reason |

READY needs the gateway too: DeepSeek is only usable through LiteLLM, and on 2026-12-04 vLLM was healthy
while a dependency break made LiteLLM answer 500 to everything.

A model reload while the machine stays reachable (profile switch, pipeline deploy) is silent until it is
ready again. The confirmed state and any unsent notifications persist in the `gpu-watch_state` volume:
restarts neither repeat nor lose a notification, and a failed publish is retried every tick (the body
then says how late it is). The very first start sends `GPU watch started` with the current state. The
ntfy topic never appears in the logs (error messages are redacted).

The image is a static musl binary on `scratch` (~2 MB, no shell, rustls with bundled root certificates),
running as `nobody` with a read-only root filesystem, no capabilities and `init: true` (so `docker stop`
is immediate).

## Deploy

`deploy-gpu-watch.yml` runs on every push to `cloud/gpu-watch/**`: the **build** job runs `cargo fmt`,
`clippy` and the tests, builds the image and pushes `ghcr.io/vitorecomp/gpu-watch:<sha>`; the **deploy**
job (environment `blog-prod`, which also holds the `NTFY_CHANNEL` secret) writes the digest-pinned
`GPU_WATCH_IMAGE` into the VM `.env` and restarts the container. Without the `NTFY_CHANNEL` secret the
topic already in the VM `.env` is kept. The VM never builds: a deploy from a workstation restarts the
image already pinned in the VM `.env`:

```bash
python3 cloud/scripts/deploy_stack.py --stack gpu-watch --host deploy@<ip> --identity-file ~/.ssh/blog_deploy \
  --init-env --sync-env NTFY_CHANNEL --dry-run    # NTFY_CHANNEL comes from the root .env
```

## Develop

```bash
cd cloud/gpu-watch
cargo fmt --check && cargo clippy --all-targets -- -D warnings && cargo test
cargo run -q -- --dry-run --test-notify
cargo run -q -- --once            # with ssh -L 4000 -L 3090 to personal-host open
GPU_WATCH_INTERVAL=5 cargo run -q -- --dry-run   # the watch loop, printing instead of publishing
```

The toolchain is pinned in [`rust-toolchain.toml`](./rust-toolchain.toml); keep `RUST_VERSION` in the
[`Dockerfile`](./Dockerfile) equal to it.

## Operate

```bash
ssh deploy@<ip> 'docker logs --tail 20 gpu-watch-watch-1'                         # transitions + sends
ssh deploy@<ip> 'docker exec gpu-watch-watch-1 /gpu-watch --once'                 # probe now
ssh deploy@<ip> 'docker exec gpu-watch-watch-1 /gpu-watch --test-notify'          # ntfy test message
```

Tuning (optional, in the VM `.env`): `GPU_WATCH_INTERVAL`, `GPU_WATCH_DOWN_AFTER`, `GPU_WATCH_UP_AFTER`,
`GPU_WATCH_STUCK_AFTER` (minutes);
`NTFY_SERVER` / `NTFY_TOKEN` for a self-hosted or protected ntfy. If `personal-host` itself is down, nothing
is sent.
