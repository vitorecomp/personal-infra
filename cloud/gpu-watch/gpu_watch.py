#!/usr/bin/env python3
"""GPU dev machine watch: ntfy notifications when the machine goes down, comes up, and DeepSeek is ready.

Runs on personal-host (cloud/gpu-watch, `network_mode: host`), where the GPU machine's reverse SSH
tunnels end on the loopback. Every GPU_WATCH_INTERVAL seconds it probes, without any credentials:
  LiteLLM   GET http://127.0.0.1:4000/health/liveliness
  switcher  GET http://127.0.0.1:3090/api/state   (vLLM health, effective profile, GPU count)
and derives one state:
  down   neither tunnel answers (VM preempted, recreating or stopped, or its stack/tunnels are down)
  up     a tunnel answers but vLLM is not serving yet (model loading, profile switch, deploy)
  ready  vLLM reports healthy
A state only counts once seen GPU_WATCH_DOWN_AFTER (down) / GPU_WATCH_UP_AFTER (up, ready) times in a
row, so a tunnel reconnect or one slow probe never notifies. Notifications: -> down (high priority),
down -> up, -> ready. ready -> up (a model reload while the machine stays up) is silent; the following
ready notifies again. The confirmed state and any unsent notifications persist in GPU_WATCH_STATE_FILE:
a restart neither repeats nor loses a notification, and a failed publish is retried on every tick.

Configuration (environment): NTFY_CHANNEL (topic, required), NTFY_SERVER (default https://ntfy.sh),
NTFY_TOKEN (optional, for a protected topic), GPU_WATCH_GATEWAY_URL, GPU_WATCH_SWITCHER_URL,
GPU_WATCH_INTERVAL (30), GPU_WATCH_DOWN_AFTER (4), GPU_WATCH_UP_AFTER (2), GPU_WATCH_STATE_FILE.
The topic is never logged. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_STATE_FILE = "/state/state.json"
LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback probes never use a proxy
STATES = ("down", "up", "ready")


def env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}", flush=True)


def duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "under a minute"
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    parts = [f"{days}d"] if days else []
    if hours:
        parts.append(f"{hours}h")
    if mins and not days:
        parts.append(f"{mins}m")
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Probe
# ---------------------------------------------------------------------------


def fetch(url: str, timeout: float = 5.0) -> tuple[int, bytes]:
    try:
        with LOCAL.open(url, timeout=timeout) as resp:
            return resp.status, resp.read(256 * 1024)
    except urllib.error.HTTPError as err:
        return err.code, b""
    except (OSError, ValueError):
        return 0, b""


def probe(gateway_url: str, switcher_url: str) -> tuple[str, dict[str, Any]]:
    gateway_status, _ = fetch(gateway_url)
    switcher_status, body = fetch(switcher_url)
    info: dict[str, Any] = {"gateway": gateway_status == 200, "switcher": switcher_status == 200}
    vllm = False
    if switcher_status == 200:
        try:
            st = json.loads(body)
            health = st.get("health") or {}
            vllm = health.get("vllm") is True
            info.update(profile=st.get("effective"), gpus=st.get("gpu_count"), image_model=st.get("image_model"),
                        image_ready=health.get("image_server"))
        except (ValueError, AttributeError):
            pass
    if not (info["gateway"] or info["switcher"]):
        return "down", info
    return ("ready" if vllm else "up"), info


def describe(info: dict[str, Any]) -> str:
    parts = []
    if info.get("profile"):
        parts.append(f"profile {info['profile']}")
    if info.get("gpus"):
        parts.append(f"{info['gpus']} GPUs")
    if info.get("image_model"):
        parts.append(f"image model {info['image_model']} {'ready' if info.get('image_ready') else 'loading'}")
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


def message(prev: str | None, new: str, state: dict[str, Any], info: dict[str, Any], now: float) -> dict[str, Any] | None:
    """The notification for a confirmed transition, or None when it stays silent (ready -> up)."""
    details = describe(info)
    if prev is None:
        return {"title": "GPU watch started", "priority": "3", "tags": "eyes",  # low (2) is silent on Android
                "body": f"Watching the GPU dev machine: it is {new.upper()} now." + (f" ({details})" if details else "")}
    if new == "down":
        up_for = f" after being up for {duration(now - state['up_since'])}" if state.get("up_since") else ""
        return {"title": "GPU dev machine is DOWN", "priority": "4", "tags": "red_circle",
                "body": f"Its tunnels to personal-host stopped answering{up_for} "
                        "(Spot preemption, VM recreation, or the stack is stopped)."}
    down_for = f" after {duration(now - state['since'])} down" if prev == "down" and state.get("since") else ""
    if new == "up" and prev == "down":
        return {"title": "GPU dev machine is UP", "priority": "3", "tags": "yellow_circle",
                "body": f"The tunnels answer again{down_for}; DeepSeek is still loading." + (f" ({details})" if details else "")}
    if new == "ready":
        if prev == "down":
            title, lead = "GPU dev machine is UP, DeepSeek READY", f"Back{down_for} and serving."
        elif state.get("ready_once"):
            title, lead = "DeepSeek is READY again", "vLLM is serving again after a reload."
        else:
            took = f" {duration(now - state['up_since'])} after the machine came up" if state.get("up_since") else ""
            title, lead = "DeepSeek is READY", f"vLLM is serving{took}."
        return {"title": title, "priority": "3", "tags": "green_circle", "body": lead + (f" ({details})" if details else "")}
    return None  # ready -> up: a model reload while the machine stays reachable


def step(state: dict[str, Any], observed: str, info: dict[str, Any], down_after: int, up_after: int, now: float) -> bool:
    """Feeds one observation; returns True when the confirmed state changed (and queues its message)."""
    if observed == state.get("candidate"):
        state["streak"] = state.get("streak", 0) + 1
    else:
        state["candidate"], state["streak"] = observed, 1
    needed = down_after if observed == "down" else up_after
    prev = state.get("confirmed")
    if observed == prev or state["streak"] < needed:
        return False
    msg = message(prev, observed, state, info, now)
    if msg:
        msg["queued_at"] = now
        state.setdefault("pending", []).append(msg)
        del state["pending"][:-10]  # keep the latest 10 if ntfy stays unreachable for long
    if observed == "down":
        state["up_since"] = None
        state["ready_once"] = False
    elif prev in (None, "down"):
        state["up_since"] = now
    if observed == "ready":
        state["ready_once"] = True
    state["confirmed"], state["since"] = observed, now
    log(f"state {prev or 'unknown'} -> {observed}" + (" (silent)" if not msg else ""))
    return True


# ---------------------------------------------------------------------------
# ntfy + persistence
# ---------------------------------------------------------------------------


def publish(server: str, topic: str, token: str, msg: dict[str, Any], now: float) -> bool:
    body = msg["body"]
    if now - msg.get("queued_at", now) > 120:
        body += f" (delayed {duration(now - msg['queued_at'])}: ntfy was unreachable)"
    headers = {"Title": msg["title"], "Priority": msg["priority"], "Tags": msg["tags"],
               "User-Agent": "personal-infra-gpu-watch/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{server.rstrip('/')}/{urllib.parse.quote(topic, safe='')}"
    req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as err:
        log(f"[error] ntfy publish failed: HTTP {err.code}")
    except (OSError, ValueError) as err:
        log(f"[error] ntfy publish failed: {type(err).__name__}")
    return False


def flush(state: dict[str, Any], server: str, topic: str, token: str, dry_run: bool, now: float) -> None:
    while state.get("pending"):
        msg = state["pending"][0]
        if dry_run:
            log(f"[dry-run] would notify: {msg['title']}: {msg['body']}")
        elif not publish(server, topic, token, msg, now):
            return  # retried on the next tick, in order
        else:
            log(f"notified: {msg['title']}")
        state["pending"].pop(0)


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) and data.get("confirmed") in (None, *STATES) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Notify ntfy when the GPU dev machine goes down / comes up / is ready.")
    parser.add_argument("--once", action="store_true", help="Probe once, print the observed state and exit")
    parser.add_argument("--dry-run", action="store_true", help="Never publish or write state; print the notifications instead")
    parser.add_argument("--test-notify", action="store_true", help="Publish one test notification and exit")
    parser.add_argument("--healthcheck", action="store_true", help="Exit 0 when the watch loop ran recently (container healthcheck)")
    args = parser.parse_args()

    interval = env_int("GPU_WATCH_INTERVAL", 30)
    state_file = Path(os.environ.get("GPU_WATCH_STATE_FILE", DEFAULT_STATE_FILE))
    heartbeat = state_file.with_name("heartbeat")
    if args.healthcheck:
        try:
            return 0 if time.time() - heartbeat.stat().st_mtime < 3 * interval + 30 else 1
        except OSError:
            return 1

    gateway_url = os.environ.get("GPU_WATCH_GATEWAY_URL", "http://127.0.0.1:4000/health/liveliness")
    switcher_url = os.environ.get("GPU_WATCH_SWITCHER_URL", "http://127.0.0.1:3090/api/state")
    if args.once:
        observed, info = probe(gateway_url, switcher_url)
        print(json.dumps({"state": observed, **info}))
        return 0

    topic = os.environ.get("NTFY_CHANNEL", "").strip()
    server = os.environ.get("NTFY_SERVER", "").strip() or "https://ntfy.sh"
    token = os.environ.get("NTFY_TOKEN", "").strip()
    if not topic and not args.dry_run:
        log("[error] NTFY_CHANNEL is not set")
        return 2
    if args.test_notify:
        ok = args.dry_run or publish(server, topic, token, {"title": "GPU watch test", "priority": "3", "tags": "test_tube",
                                                           "body": "Test notification from personal-host."}, time.time())
        log("test notification " + ("(dry-run)" if args.dry_run else "sent" if ok else "FAILED"))
        return 0 if ok else 1

    down_after, up_after = env_int("GPU_WATCH_DOWN_AFTER", 4), env_int("GPU_WATCH_UP_AFTER", 2)
    state = {} if args.dry_run else load_state(state_file)
    state.update(candidate=None, streak=0)  # streaks restart with the process; the confirmed state does not
    log(f"watching (every {interval}s; down after {down_after}, up/ready after {up_after} probes in a row; "
        f"last state: {state.get('confirmed') or 'unknown'})")
    while True:
        now = time.time()
        observed, info = probe(gateway_url, switcher_url)
        step(state, observed, info, down_after, up_after, now)
        flush(state, server, topic, token, args.dry_run, now)
        if not args.dry_run:
            try:
                save_state(state_file, state)
                heartbeat.touch()
            except OSError as err:
                log(f"[error] cannot write {state_file}: {err}")
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main())
