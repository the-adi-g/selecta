# syntax=docker/dockerfile:1
# selecta container image — the "clone and run" path.

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Native dependencies invoked as subprocesses (kept at arm's length):
#   ffmpeg   — WAV/AIFF → FLAC transcode on ingest
#   ca-certs — fetching the pinned sockseek release at runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install dependencies first (better layer caching), then the package.
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install '.[spotify]'

# Config and data are mounted at runtime; the path env vars derive from APP_NAME.
ENV SELECTA_CONFIG_DIR=/config \
    SELECTA_DATA_DIR=/data
VOLUME ["/config", "/data"]

ENTRYPOINT ["selecta"]
CMD ["run"]
