#!/usr/bin/env bash
# Build the Remote's package (BL-13, since 1.3.0-madalone.8).
#
# One script for both builds: .github/workflows/build.yml runs it on GitHub's ARM64 runner,
# and a local test build runs it the same way from Git Bash (Docker Desktop emulates ARM64).
# It starts the pinned Debian bookworm image below and builds inside it, on a copy of the tree:
# PyInstaller bundles some C libraries (libstdc++) from the machine it runs on, so the build
# machine decides which glibc the package needs. Bookworm has glibc 2.36; GitHub's Ubuntu
# 24.04 runner has 2.39, above the Remote's: 2.38, as measured on a Remote 3 with firmware 2.13.1
# (madalone.8's start-up line, 2026-12-04; UC documents none).
#
# Inside: binutils from Debian (PyInstaller's objdump); uv (pinned) installs exactly what uv.lock locks, with the Python of .python-version
# downloaded by uv; PyInstaller freezes intg-broadlink/driver.py; tools/check_glibc.py checks
# every binary against 2.38; the package uc-intg-<driver_id>-<version>-aarch64.tar.gz
# (driver.json + bin/) is written to the repo root.
#
# usage: tools/build_package.sh
set -euo pipefail

IMAGE="python:3.14-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d"
UV_VERSION="0.13.10"

if [ "${1:-}" != "--inside" ]; then
    cd "$(dirname "$0")/.."
    repo=$(pwd -W 2>/dev/null || pwd)   # Git Bash on Windows needs the Windows form for Docker
    MSYS_NO_PATHCONV=1 exec docker run --rm --platform=linux/arm64 \
        -e UV_VERSION="$UV_VERSION" -v "$repo":/src:ro -v "$repo":/out \
        "$IMAGE" bash /src/tools/build_package.sh --inside
fi

# ---- inside the container ----
[ "$(uname -m)" = "aarch64" ] || { echo "build_package.sh: not ARM64 ($(uname -m))" >&2; exit 1; }
ldd --version | sed -n 1p
# PyInstaller needs objdump (binutils) on Linux to find a binary's libraries.
timeout 600 apt-get -o Acquire::Retries=3 update -qq
DEBIAN_FRONTEND=noninteractive timeout 600 apt-get -o Acquire::Retries=3 install -y -qq --no-install-recommends binutils >/dev/null
python3 -m pip install --quiet --root-user-action=ignore --disable-pip-version-check "uv==${UV_VERSION}"

mkdir -p /work
(cd /src && tar cf - --exclude=./.git --exclude=./build --exclude=./dist --exclude=./artifacts \
    --exclude=./.venv --exclude='./*.tar.gz' .) | (cd /work && tar xf -)
cd /work

DRIVER_ID=$(python3 -c 'import json; print(json.load(open("driver.json"))["driver_id"])')
VERSION=$(python3 -c 'import json; print(json.load(open("driver.json"))["version"])')
NAME="uc-intg-${DRIVER_ID}-${VERSION}-aarch64"

export UV_PYTHON_PREFERENCE=only-managed
uv --version
uv python install
uv sync --locked --no-default-groups --group build
uv run --no-sync python --version

uv run --no-sync python -m PyInstaller --clean --noconfirm --onedir \
    --name "intg-${DRIVER_ID}" --collect-all zeroconf intg-broadlink/driver.py

mkdir -p artifacts/bin
mv "dist/intg-${DRIVER_ID}"/* artifacts/bin/
mv "artifacts/bin/intg-${DRIVER_ID}" artifacts/bin/driver
cp driver.json artifacts/

uv run --no-sync python tools/check_glibc.py artifacts --max-glibc 2.38

tar czf "/out/${NAME}.tar.gz" -C artifacts .
cd /out
ls -la "${NAME}.tar.gz"
sha256sum "${NAME}.tar.gz"
echo "PACKAGE=${NAME}.tar.gz"
