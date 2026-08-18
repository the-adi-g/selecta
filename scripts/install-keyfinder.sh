#!/usr/bin/env bash
# Install keyfinder-cli (GPL; used by selecta strictly as a subprocess).
#
# macOS: brew. Linux: builds libkeyfinder + keyfinder-cli from source into
# ~/.local. Idempotent: exits early if keyfinder-cli is already on PATH.
set -euo pipefail

LIBKEYFINDER_REF=2.2.8
KEYFINDER_CLI_REF=v1.2.0

if command -v keyfinder-cli >/dev/null 2>&1; then
  echo "keyfinder-cli already installed: $(command -v keyfinder-cli)"
  exit 0
fi

os="$(uname -s)"
if [ "$os" = "Darwin" ]; then
  if ! command -v brew >/dev/null 2>&1; then
    echo "Homebrew not found — install it from https://brew.sh, then re-run." >&2
    exit 1
  fi
  brew install keyfinder-cli
  exit 0
fi

# Linux: source build into ~/.local
if command -v apt-get >/dev/null 2>&1; then
  echo "Installing build dependencies (sudo needed)…"
  sudo apt-get update
  sudo apt-get install -y --no-install-recommends \
    build-essential cmake git pkg-config \
    libfftw3-dev libavcodec-dev libavformat-dev libavutil-dev libswresample-dev
else
  echo "No apt-get; install cmake, git, pkg-config, fftw3 + libav dev headers manually." >&2
fi

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

git clone --depth 1 --branch "$LIBKEYFINDER_REF" \
  https://github.com/mixxxdj/libkeyfinder "$workdir/libkeyfinder"
cmake -S "$workdir/libkeyfinder" -B "$workdir/build-lkf" \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$HOME/.local" \
  -DCMAKE_INSTALL_LIBDIR=lib -DBUILD_TESTING=OFF
cmake --build "$workdir/build-lkf" --parallel
cmake --install "$workdir/build-lkf"

git clone --depth 1 --branch "$KEYFINDER_CLI_REF" \
  https://github.com/EvanPurkhiser/keyfinder-cli "$workdir/keyfinder-cli"
PKG_CONFIG_PATH="$HOME/.local/lib/pkgconfig" make -C "$workdir/keyfinder-cli"
make -C "$workdir/keyfinder-cli" install PREFIX="$HOME/.local"

echo
echo "Installed keyfinder-cli to ~/.local/bin."
echo "Make sure ~/.local/bin is on your PATH, and ~/.local/lib is visible to the"
echo "loader (e.g. export LD_LIBRARY_PATH=\"\$HOME/.local/lib:\${LD_LIBRARY_PATH:-}\")."
