#!/usr/bin/env bash
# From clone to a talking avatar: builds the worker image if it is missing, checks that .env has the required values
# (names only, values are never printed), then serves the local demo on http://127.0.0.1:8765.
# Running this starts PAID sessions (Agora ConvoAI and RTC minutes, Ojin credits) once you click Start in the page.
set -euo pipefail
cd "$(dirname "$0")/.."
IMAGE=ojin-agora-worker:amd64

[ -f .env ] || { echo "no .env: run 'cp .env.example .env' and fill in the values" >&2; exit 2; }
for name in AGORA_APP_ID AGORA_APP_CERTIFICATE OJIN_API_KEY OJIN_FACE_CONFIG_ID; do
  grep -Eq "^(export )?${name}=.+" .env || { echo "missing value in .env for: ${name}" >&2; exit 2; }
done
command -v docker >/dev/null || { echo "docker not found" >&2; exit 2; }
command -v uv >/dev/null || { echo "uv not found (https://docs.astral.sh/uv/)" >&2; exit 2; }

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  docker build --platform linux/amd64 -t "$IMAGE" -f docker/Dockerfile .
fi
uv sync
PYTHONUNBUFFERED=1 AGORA_ENV_SECRETS_FILE=.env AGORA_CAPTURE_APPROVED=yes exec uv run python scripts/demo_server.py --live "$@"
