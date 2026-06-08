# syntax=docker/dockerfile:1
# selecta container image — the "clone and run" path (PRD §5.2, §9).
#
# NOTE: this image is LARGE. essentia-tensorflow pulls in TensorFlow; expect a
# multi-GB image. That is the price of bundling the analysis stack so a stranger
# can run the pipeline without fighting native dependencies.
FROM python:3.11-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Native dependencies invoked as subprocesses (kept at arm's length, golden rule #5):
#   ffmpeg         — audio decode + WAV→FLAC transcode
#   keyfinder-cli  — musical key detection (optional; falls back to Essentia)
#   unzip/ca-certs — fetching the pinned sldl release at runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        keyfinder-cli \
        ca-certificates \
        unzip \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install dependencies first (better layer caching), then the package.
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install '.[analysis,spotify]'

# Config and data are mounted at runtime; the path env vars derive from APP_NAME.
ENV SELECTA_CONFIG_DIR=/config \
    SELECTA_DATA_DIR=/data
VOLUME ["/config", "/data"]

ENTRYPOINT ["selecta"]
CMD ["run"]
