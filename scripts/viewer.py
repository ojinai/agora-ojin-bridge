"""Headless viewer, runs INSIDE the worker image as a normal user (uid 100 by default env):

    docker run --rm --platform linux/amd64 --env-file <env> -v $PWD/evidence:/evidence \
        ojin-agora-worker:amd64 python -m ojin_agora_gateway.viewer

Env: AGORA_APP_ID, AGORA_TOKEN, AGORA_CHANNEL, AGORA_UID (100), WORKER_OUT_DIR, WORKER_MAX_SECONDS.
This file is a thin entry point so `python /scripts/viewer.py` works too.
"""

from ojin_agora_gateway.viewer import main

if __name__ == "__main__":
    raise SystemExit(main())
