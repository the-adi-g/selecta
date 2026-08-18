#!/usr/bin/env bash
# Install keyfinder-cli (GPL; used by selecta strictly as a subprocess).
#
# There is no packaged build on Homebrew or Debian, so this builds it from
# source into ~/.local — with libkeyfinder from brew on macOS, or also from
# source on Linux. Idempotent: exits early if keyfinder-cli is already on PATH.
set -euo pipefail

LIBKEYFINDER_REF=2.2.8
KEYFINDER_CLI_REF=v1.2.0

if command -v keyfinder-cli >/dev/null 2>&1; then
  echo "keyfinder-cli already installed: $(command -v keyfinder-cli)"
  exit 0
fi

os="$(uname -s)"
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT
PREFIX="$HOME/.local"

if [ "$os" = "Darwin" ]; then
  if ! command -v brew >/dev/null 2>&1; then
    echo "Homebrew not found — install it from https://brew.sh, then re-run." >&2
    exit 1
  fi
  echo "Installing build dependencies via Homebrew…"
  brew install --quiet libkeyfinder ffmpeg cmake pkg-config
  PKGCFG="$(brew --prefix)/lib/pkgconfig"
else
  if command -v apt-get >/dev/null 2>&1; then
    echo "Installing build dependencies (sudo needed)…"
    sudo apt-get update
    sudo apt-get install -y --no-install-recommends \
      build-essential cmake git pkg-config \
      libfftw3-dev libavcodec-dev libavformat-dev libavutil-dev libswresample-dev
  else
    echo "No apt-get; install cmake, git, pkg-config, fftw3 + libav dev headers manually." >&2
  fi
  # libkeyfinder has no Debian package either — build it from source.
  git clone --depth 1 --branch "$LIBKEYFINDER_REF" \
    https://github.com/mixxxdj/libkeyfinder "$workdir/libkeyfinder"
  cmake -S "$workdir/libkeyfinder" -B "$workdir/build-lkf" \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$PREFIX" \
    -DCMAKE_INSTALL_LIBDIR=lib -DBUILD_TESTING=OFF
  cmake --build "$workdir/build-lkf" --parallel
  cmake --install "$workdir/build-lkf"
  PKGCFG="$PREFIX/lib/pkgconfig"
fi

git clone --depth 1 --branch "$KEYFINDER_CLI_REF" \
  https://github.com/EvanPurkhiser/keyfinder-cli "$workdir/keyfinder-cli"
PKG_CONFIG_PATH="$PKGCFG:${PKG_CONFIG_PATH:-}" cmake -S "$workdir/keyfinder-cli" \
  -B "$workdir/build-cli" -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$PREFIX"
cmake --build "$workdir/build-cli" --parallel
cmake --install "$workdir/build-cli"

echo
echo "Installed keyfinder-cli to $PREFIX/bin."
echo "Make sure $PREFIX/bin is on your PATH."
if [ "$os" != "Darwin" ]; then
  echo "Also make $PREFIX/lib visible to the loader, e.g.:"
  echo "  export LD_LIBRARY_PATH=\"$PREFIX/lib:\${LD_LIBRARY_PATH:-}\""
fi
