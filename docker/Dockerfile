# syntax=docker/dockerfile:1
# selecta container image — the "clone and run" path.
#
# NOTE: this image is LARGE. essentia-tensorflow pulls in TensorFlow; expect a
# multi-GB image. That is the price of bundling the analysis stack so a stranger
# can run the pipeline without fighting native dependencies.

# --- Stage 1: build keyfinder-cli from source ------------------------------- #
# There is no Debian package for keyfinder-cli; both it and libkeyfinder are
# GPL and invoked strictly as a subprocess (see LICENSES.md), so we compile
# them here and copy only the artifacts into the runtime image.
FROM python:3.11-slim AS keyfinder-builder

ARG LIBKEYFINDER_REF=2.2.8
ARG KEYFINDER_CLI_REF=v1.2.0

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential cmake git pkg-config ca-certificates \
        libfftw3-dev libavcodec-dev libavformat-dev libavutil-dev libswresample-dev \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 --branch "$LIBKEYFINDER_REF" \
        https://github.com/mixxxdj/libkeyfinder /src/libkeyfinder \
    && cmake -S /src/libkeyfinder -B /build/libkeyfinder \
        -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr/local \
        -DCMAKE_INSTALL_LIBDIR=lib -DBUILD_TESTING=OFF \
    && cmake --build /build/libkeyfinder --parallel \
    && cmake --install /build/libkeyfinder

RUN git clone --depth 1 --branch "$KEYFINDER_CLI_REF" \
        https://github.com/EvanPurkhiser/keyfinder-cli /src/keyfinder-cli \
    && PKG_CONFIG_PATH=/usr/local/lib/pkgconfig cmake -S /src/keyfinder-cli \
        -B /build/keyfinder-cli -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_INSTALL_PREFIX=/usr/local \
    && cmake --build /build/keyfinder-cli --parallel \
    && cmake --install /build/keyfinder-cli

# --- Stage 2: runtime ------------------------------------------------------- #
FROM python:3.11-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Native dependencies invoked as subprocesses (kept at arm's length):
#   ffmpeg   — audio decode + WAV→FLAC transcode (also provides the libav*
#              runtime libraries keyfinder-cli links against)
#   libfftw3 — libkeyfinder's FFT backend
#   ca-certs — fetching the pinned sockseek release + Essentia models at runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        libfftw3-double3 \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=keyfinder-builder /usr/local/bin/keyfinder-cli /usr/local/bin/
COPY --from=keyfinder-builder /usr/local/lib/libkeyfinder.so* /usr/local/lib/
RUN ldconfig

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
