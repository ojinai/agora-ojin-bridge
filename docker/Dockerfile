# Worker image for the Ojin x Agora bridge. Build from the repo root:
#   docker build --platform linux/amd64 -t ojin-agora-worker:amd64 -f docker/Dockerfile .
# The Agora server SDK is Linux only and ships x86-64 libraries, so build and run linux/amd64
# (emulated on Apple silicon, which lowers the frame rate).
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md /app/
COPY src /app/src
# Installs the package with its worker extra (Agora server SDK, numpy, ojin-client, ...).
RUN pip install --no-cache-dir ".[worker]"
# The SDK downloads its native libraries on first import; import once at build time so the image is self-contained.
RUN python -c "import agora.rtc.agora_service"
# /app/src comes first so a bind-mounted ./src (the demo script does this) overrides the installed copy without a rebuild.
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1
# Configuration is by environment variables (see README); the demo server sets them for you.
CMD ["python", "-m", "ojin_agora_gateway.worker"]
