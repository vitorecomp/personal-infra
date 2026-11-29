#!/usr/bin/env python3
"""Idempotently points a local OpenCode at the private LiteLLM gateway of the GPU dev machine.

The gateway (development/gpu-dev-machine, LiteLLM in front of vLLM) is reachable from this workstation only through
an SSH port forward to personal-host, e.g.:

    ssh -N -L 4000:127.0.0.1:4000 -L 3080:127.0.0.1:3080 ubuntu@<personal-host>

What it does (merging into the existing OpenCode config, every other setting is kept):
  * adds/updates one OpenAI-compatible provider (default id `litellm`) with the gateway's model and its real limits
    (vLLM serves --max-model-len=65536; a larger output budget is rejected);
  * makes that model OpenCode's default (`--no-default-model` leaves the current default alone);
  * the API key never enters the config file: by default it is copied from development/.env (LITELLM_MASTER_KEY) to
    a mode-0600 key file the config references as `{file:...}`; `--key-source env` uses `{env:LITELLM_MASTER_KEY}`.

Modes: `--dry-run` prints the changes without writing; `--check` also asks the gateway for its models and for one
tool call (OpenCode depends on tool calling). Writes are atomic and only happen when something changed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
DEFAULT_DOTENV = REPO_ROOT / "development" / ".env"
XDG_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
DEFAULT_CONFIG = XDG_CONFIG / "opencode" / "opencode.json"
DEFAULT_KEY_DIR = XDG_CONFIG / "opencode" / "secrets"
SCHEMA_URL = "https://opencode.ai/config.json"
KEY_VAR = "LITELLM_MASTER_KEY"


def read_dotenv(path: Path) -> dict[str, str]:
    """Parses KEY=VALUE lines (quotes stripped, comments ignored); empty when the file does not exist."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def load_config(path: Path) -> dict:
    """Existing OpenCode config, or a fresh one. Refuses JSON-with-comments rather than dropping the comments."""
    if not path.exists():
        return {"$schema": SCHEMA_URL}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as err:
        sys.exit(f"[error] {path} is not plain JSON ({err}); edit it by hand or pass --config to another file.")
    if not isinstance(data, dict):
        sys.exit(f"[error] {path} does not contain a JSON object.")
    return data


def provider_block(args: argparse.Namespace, api_key_ref: str) -> dict:
    return {
        "npm": "@ai-sdk/openai-compatible",
        "name": args.provider_name,
        "options": {"baseURL": args.base_url, "apiKey": api_key_ref},
        "models": {
            args.model_id: {
                "name": args.model_name,
                "limit": {"context": args.context, "output": args.output},
            }
        },
    }


def write_atomic(path: Path, content: str, mode: int, dry_run: bool) -> bool:
    """Writes `content` if it differs; returns True when it changed (or would change in --dry-run)."""
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return False
    if dry_run:
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


def request_json(url: str, key: str, body: dict | None, timeout: int) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET")
    req.add_header("Authorization", f"Bearer {key}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read().decode() or "{}")
        except ValueError:
            return err.code, {}


def check_gateway(args: argparse.Namespace, key: str, tunnel_host: str) -> int:
    base = args.base_url.rstrip("/")
    try:
        status, models = request_json(f"{base}/models", key, None, 15)
    except (urllib.error.URLError, OSError) as err:
        print(f"[error] Gateway unreachable at {base} ({getattr(err, 'reason', err)}).")
        print("        Start the SSH forward first:")
        print(f"        ssh -N -L 4000:127.0.0.1:4000 -L 3080:127.0.0.1:3080 ubuntu@{tunnel_host or '<personal-host>'}")
        print("        (or the GPU VM is down: preempted VMs take about an hour to resume)")
        return 1
    ids = [m.get("id") for m in models.get("data", [])]
    if status != 200 or args.model_id not in ids:
        print(f"[error] GET /models answered HTTP {status}; models: {ids or 'none'} (want {args.model_id}).")
        return 1
    print(f"[ok] Gateway answers; it serves {args.model_id}.")
    tool = {"type": "function", "function": {"name": "read_file", "description": "Read a file from the workspace",
                                              "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                                                             "required": ["path"]}}}
    body = {"model": args.model_id, "max_tokens": 1024, "tool_choice": "auto", "tools": [tool],
            "messages": [{"role": "user", "content": "Read the file README.md using the tool."}]}
    print("[check] Asking for one tool call (the model reasons first; up to a few minutes)...")
    try:
        status, reply = request_json(f"{base}/chat/completions", key, body, 600)
    except (urllib.error.URLError, OSError) as err:
        print(f"[error] Tool-call request failed: {getattr(err, 'reason', err)}")
        return 1
    calls = ((reply.get("choices") or [{}])[0].get("message") or {}).get("tool_calls") or []
    if status == 200 and calls:
        fn = calls[0].get("function", {})
        print(f"[ok] Tool calling works: {fn.get('name')}({fn.get('arguments')}).")
        return 0
    print(f"[error] No tool call came back (HTTP {status}): {json.dumps(reply)[:300]}")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Point a local OpenCode at the private LiteLLM gateway (GPU dev machine).")
    parser.add_argument("--config", type=Path, default=Path(os.environ.get("OPENCODE_CONFIG", DEFAULT_CONFIG)),
                        help=f"OpenCode config file (default: $OPENCODE_CONFIG or {DEFAULT_CONFIG})")
    parser.add_argument("--dotenv", type=Path, default=DEFAULT_DOTENV, help=f"Where {KEY_VAR} lives (default: {DEFAULT_DOTENV})")
    parser.add_argument("--base-url", default=os.environ.get("LITELLM_BASE_URL", "http://127.0.0.1:4000/v1"),
                        help="Gateway URL through the SSH forward (default: http://127.0.0.1:4000/v1)")
    parser.add_argument("--provider-id", default="litellm", help="Provider id in the OpenCode config (default: litellm)")
    parser.add_argument("--provider-name", default="Private DeepSeek (LiteLLM)", help="Provider display name")
    parser.add_argument("--model-id", default="deepseek-v4.1-flash", help="Model id served by LiteLLM (default: deepseek-v4.1-flash)")
    parser.add_argument("--model-name", default="DeepSeek V4.1 Flash (private)", help="Model display name")
    parser.add_argument("--context", type=int, default=65536, help="Context window (vLLM --max-model-len; default: 65536)")
    parser.add_argument("--output", type=int, default=8192, help="Output token cap (default: 8192)")
    parser.add_argument("--key-source", choices=("file", "env"), default="file",
                        help=f"file: copy {KEY_VAR} to a 0600 key file referenced as {{file:...}} (default); env: {{env:{KEY_VAR}}}")
    parser.add_argument("--key-file", type=Path, default=None, help=f"Key file for --key-source file (default: {DEFAULT_KEY_DIR}/<provider-id>.key)")
    parser.add_argument("--no-default-model", action="store_true", help="Do not make this model OpenCode's default")
    parser.add_argument("--check", action="store_true", help="Also check the gateway: models, then one tool call")
    parser.add_argument("--dry-run", action="store_true", help="Show what would change without writing anything")
    args = parser.parse_args()

    env = read_dotenv(args.dotenv)
    key = os.environ.get(KEY_VAR) or env.get(KEY_VAR, "")
    if args.key_source == "file" or args.check:
        if not key or key == "__generate__":
            sys.exit(f"[error] {KEY_VAR} not found in the environment or {args.dotenv} (run development/scripts/setup.sh first).")

    key_file = (args.key_file or DEFAULT_KEY_DIR / f"{args.provider_id}.key").expanduser()
    api_key_ref = f"{{file:{key_file}}}" if args.key_source == "file" else f"{{env:{KEY_VAR}}}"

    config = load_config(args.config)
    desired = dict(config)
    desired.setdefault("$schema", SCHEMA_URL)
    desired["provider"] = {**(config.get("provider") or {}), args.provider_id: provider_block(args, api_key_ref)}
    if not args.no_default_model:
        desired["model"] = f"{args.provider_id}/{args.model_id}"
    prefix = "[dry-run] Would update" if args.dry_run else "[ok] Updated"

    if args.key_source == "file":
        if write_atomic(key_file, key + "\n", 0o600, args.dry_run):
            print(f"{prefix} key file {key_file} (mode 0600; the key itself is never printed).")
        else:
            print(f"[ok] Key file {key_file} already current.")
        if not args.dry_run:
            os.chmod(key_file.parent, 0o700)

    rendered = json.dumps(desired, indent=2) + "\n"
    mode = args.config.stat().st_mode & 0o777 if args.config.exists() else 0o644
    if write_atomic(args.config, rendered, mode, args.dry_run):
        print(f"{prefix} {args.config}: provider '{args.provider_id}' -> {args.base_url}, model {args.model_id} "
              f"(context {args.context}, output {args.output})"
              + ("" if args.no_default_model else f", default model {args.provider_id}/{args.model_id}") + ".")
    else:
        print(f"[ok] {args.config} already points OpenCode at {args.base_url}.")
    if args.key_source == "env":
        print(f"[info] Export {KEY_VAR} before starting opencode (it is read from the environment).")

    rc = check_gateway(args, key, env.get("TUNNEL_SSH_HOST", "")) if args.check else 0
    if rc == 0:
        print("[next] Keep the SSH forward running, then start `opencode` (model: "
              f"{args.provider_id}/{args.model_id}).")
    return rc


if __name__ == "__main__":
    sys.exit(main())
