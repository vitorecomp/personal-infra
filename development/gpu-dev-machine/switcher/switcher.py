#!/usr/bin/env python3
"""GPU profile switcher: a small private web UI + JSON API (stdlib only).

Shows which deployment profile runs on the GPU dev machine (DeepSeek only, or DeepSeek + one image model), the
state of the last switch, per-GPU memory, and service health; requests profile switches; and offers a prompt box
that generates an image through the LiteLLM gateway (diffusion settings go in `extra_body`).

It never touches Podman itself: a switch only writes $PROFILE_DIR/request. The host's gpu-profile.path unit sees
the file and runs `gpu-profile apply` (installed by deploy_gpu_stack.sh), which validates the request against
profiles.json, takes the stack lock shared with pipeline deploys, applies it and writes status.json.
Reachable only through the reverse tunnel to personal-host (127.0.0.1:3090 there); SSH is the only gate.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("SWITCHER_PORT", "3090"))
PROFILE_DIR = Path(os.environ.get("PROFILE_DIR", "/profile"))
PROFILES_FILE = Path(os.environ.get("PROFILES_FILE", "/etc/gpu-profiles/profiles.json"))
LITELLM_BASE = os.environ.get("LITELLM_BASE_URL", "http://litellm:4000/v1").rstrip("/")
LITELLM_KEY = os.environ.get("LITELLM_MASTER_KEY", "")
VLLM_HEALTH = os.environ.get("VLLM_HEALTH_URL", "http://vllm-server:8000/health")
IMAGE_HEALTH = os.environ.get("IMAGE_HEALTH_URL", "http://image-server:8091/health")
INDEX_HTML = Path(__file__).with_name("index.html")


def load_profiles() -> dict:
    return json.loads(PROFILES_FILE.read_text())


def read_text(path: Path) -> str | None:
    try:
        return path.read_text().strip() or None
    except OSError:
        return None


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def probe(url: str, timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except (OSError, urllib.error.URLError):
        return False


def gpu_memory() -> list[dict]:
    """Per-GPU memory via nvidia-smi (NVML only: it creates no CUDA context and uses no GPU memory)."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.used,memory.total,utilization.gpu", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    gpus = []
    for line in out.strip().splitlines():
        idx, used, total, util = [x.strip() for x in line.split(",")]
        gpus.append({"index": int(idx), "used_mib": int(used), "total_mib": int(total), "util_pct": int(util)})
    return gpus


def state() -> dict:
    cfg = load_profiles()
    effective = read_text(PROFILE_DIR / "effective") or cfg["default"]
    image = (cfg["profiles"].get(effective) or {}).get("image")
    gpus = gpu_memory()
    return {
        "default": cfg["default"],
        "profiles": [
            {"id": pid, "label": p["label"], "description": p.get("description", ""),
             "min_gpus": p.get("min_gpus", 1), "image": (p.get("image") or {}).get("name")}
            for pid, p in cfg["profiles"].items()
        ],
        "active": read_text(PROFILE_DIR / "active") or cfg["default"],
        "effective": effective,
        "status": read_json(PROFILE_DIR / "status.json") or {"state": "unknown"},
        "gpus": gpus,
        "gpu_count": len(gpus),
        "health": {
            "vllm": probe(VLLM_HEALTH),
            "image_server": probe(IMAGE_HEALTH) if image else None,
        },
        "image_model": image,
    }


def request_switch(profile: str) -> tuple[int, dict]:
    cfg = load_profiles()
    if profile not in cfg["profiles"]:
        return 400, {"error": f"unknown profile '{profile}'"}
    st = read_json(PROFILE_DIR / "status.json") or {}
    if st.get("state") in ("queued", "waiting", "applying"):
        return 409, {"error": f"a switch to '{st.get('profile')}' is still {st['state']}"}
    req = {"profile": profile, "id": uuid.uuid4().hex, "requested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    tmp = PROFILE_DIR / ".request.tmp"
    tmp.write_text(json.dumps(req))
    tmp.replace(PROFILE_DIR / "request")  # atomic: the path unit only ever sees a complete request
    return 202, {"accepted": req}


def generate_image(body: dict) -> tuple[int, dict]:
    """Calls LiteLLM's /v1/images/generations; diffusion settings travel in extra_body (forwarded as-is)."""
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        return 400, {"error": "prompt is required"}
    payload: dict = {"model": "image", "prompt": prompt, "n": int(body.get("n") or 1), "size": body.get("size") or "1024x1024"}
    extra = {k: body[k] for k in ("seed", "num_inference_steps", "guidance_scale", "true_cfg_scale", "negative_prompt")
             if body.get(k) not in (None, "")}
    if extra:
        payload["extra_body"] = extra
    req = urllib.request.Request(
        f"{LITELLM_BASE}/images/generations", data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {LITELLM_KEY}", "Content-Type": "application/json"},
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=900) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, {"error": err.read().decode("utf-8", "replace")[:1000]}
    except OSError as err:
        return 502, {"error": f"gateway unreachable: {err}"}
    images = [d.get("b64_json") for d in data.get("data", []) if d.get("b64_json")]
    return 200, {"images": images, "seconds": round(time.monotonic() - started, 1), "sent": {k: v for k, v in payload.items()}}


class Handler(BaseHTTPRequestHandler):
    server_version = "gpu-switcher/1.0"

    def _send(self, code: int, body: dict | str, ctype: str = "application/json") -> None:
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/", "/index.html"):
            self._send(200, INDEX_HTML.read_text(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
            self._send(200, state())
        elif self.path == "/healthz":
            self._send(200, {"ok": True})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/api/profile":
            code, body = request_switch(str(self._body().get("profile", "")))
            self._send(code, body)
        elif self.path == "/api/image":
            code, body = generate_image(self._body())
            self._send(code, body)
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, fmt: str, *args: object) -> None:  # one line per request, no bodies (prompts stay private)
        print(f"[switcher] {self.address_string()} {fmt % args}", flush=True)


if __name__ == "__main__":
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[switcher] Listening on 0.0.0.0:{PORT} (profiles: {PROFILES_FILE})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
