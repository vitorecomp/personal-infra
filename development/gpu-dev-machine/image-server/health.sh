#!/usr/bin/env bash
# Healthy when the profile has no image model (idle) or when vllm-omni answers its health endpoint.
[[ -e /tmp/image-idle ]] && exit 0
python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${IMAGE_SERVER_PORT:-8091}/health', timeout=5)"
