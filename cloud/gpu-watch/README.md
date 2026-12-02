# gpu-watch

ntfy notifications for the GPU dev machine ([`development/`](../../development/README.md)), sent from
`personal-host`, the endpoint of the machine's reverse SSH tunnels. The watch has to live outside the
GPU VM, because it must keep running while that VM is preempted or being recreated.

[`gpu_watch.py`](./gpu_watch.py) (standard library only) probes the tunnels on the VM's loopback every 30 s,
with no credentials:

| Probe | Meaning |
| :--- | :--- |
| `GET 127.0.0.1:4000/health/liveliness` (LiteLLM) | tunnel + gateway alive |
| `GET 127.0.0.1:3090/api/state` (profile switcher) | tunnel alive; `health.vllm`, effective profile, GPU count |

| State | When | Notification |
| :--- | :--- | :--- |
| **down** | neither tunnel answers for 4 probes in a row (~2 min) | `GPU dev machine is DOWN` (high priority), with how long it was up |
| **up** | a tunnel answers, vLLM not serving yet (2 probes) | `GPU dev machine is UP`, with how long it was down |
| **ready** | vLLM healthy (2 probes) | `DeepSeek is READY` (time since it came up), or `READY again` after a reload |

A model reload while the machine stays reachable (profile switch, pipeline deploy) is silent until it is
ready again. The confirmed state and any unsent notifications persist in the `gpu-watch_state` volume:
restarts neither repeat nor lose a notification, and a failed publish is retried every tick (the body
then says how late it is). The very first start sends `GPU watch started` with the current state.

## Deploy

`deploy-gpu-watch.yml` deploys it on every push to `cloud/gpu-watch/**` (environment `blog-prod`, which
also holds the `NTFY_CHANNEL` secret; without that secret the topic already in the VM `.env` is kept).
From a workstation:

```bash
python3 cloud/scripts/deploy_stack.py --stack gpu-watch --host deploy@<ip> --identity-file ~/.ssh/blog_deploy \
  --init-env --sync-env NTFY_CHANNEL --dry-run    # NTFY_CHANNEL comes from the root .env
```

## Operate

```bash
ssh deploy@<ip> 'docker logs --tail 20 gpu-watch-watch-1'                                  # transitions + sends
ssh deploy@<ip> 'docker exec gpu-watch-watch-1 python /app/gpu_watch.py --once'             # probe now
ssh deploy@<ip> 'docker exec gpu-watch-watch-1 python /app/gpu_watch.py --test-notify'      # ntfy test message
python3 cloud/gpu-watch/gpu_watch.py --once     # from a workstation with ssh -L 4000 -L 3090 open
```

Tuning (optional, in the VM `.env`): `GPU_WATCH_INTERVAL`, `GPU_WATCH_DOWN_AFTER`, `GPU_WATCH_UP_AFTER`;
`NTFY_SERVER` / `NTFY_TOKEN` for a self-hosted or protected ntfy. If `personal-host` itself is down, nothing
is sent.
