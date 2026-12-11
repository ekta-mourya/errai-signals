#!/usr/bin/env bash
# Build an install bundle for a machine with no internet access.
# Run it where the internet is reachable; copy the .tar.gz across; run deploy/install_offline.sh there.
#
#   deploy/make_offline_bundle.sh [python-version] [platform]
#   deploy/make_offline_bundle.sh 3.12                  # Linux x86_64 (default)
#   deploy/make_offline_bundle.sh 3.11 aarch64          # Linux ARM servers
#
# The bundle holds: the source, the tests and their sample files, one wheel per dependency for that
# Python version and platform (no compiler needed on site), the exact versions resolved (requirements.lock),
# and SHA256SUMS for every file so the receiving side can check nothing changed in transit.
set -euo pipefail

PY_VERSION="${1:-3.12}"
ARCH="${2:-x86_64}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(git -C "$REPO" describe --always --dirty 2>/dev/null || echo unversioned)"
NAME="errai-signals-${VERSION}-py${PY_VERSION}-linux_${ARCH}"
WORK="$(mktemp -d)"
STAGE="$WORK/$NAME"
trap 'rm -rf "$WORK"' EXIT

mkdir -p "$STAGE/wheels"
cp -r "$REPO/errai_signals" "$REPO/tests" "$REPO/deploy" "$REPO/docs" "$STAGE/"
cp "$REPO/requirements.txt" "$REPO/README.md" "$REPO/LICENSE" "$REPO/NOTICE" "$STAGE/"
find "$STAGE" -name '__pycache__' -prune -exec rm -rf {} +

python3 -m pip download --quiet --only-binary=:all: \
    --python-version "$PY_VERSION" --implementation cp \
    --platform "manylinux2014_${ARCH}" --platform "manylinux_2_17_${ARCH}" --platform "manylinux_2_28_${ARCH}" \
    -r "$REPO/requirements.txt" -d "$STAGE/wheels"

# The exact versions in this bundle, read back from the wheel file names.
{
    echo "# Resolved for Python ${PY_VERSION}, linux ${ARCH}, on $(date -u +%Y-%m-%dT%H:%MZ) from requirements.txt."
    for wheel in "$STAGE"/wheels/*.whl; do
        base="$(basename "$wheel")"
        echo "$(echo "$base" | cut -d- -f1 | tr '_' '-')==$(echo "$base" | cut -d- -f2)"
    done | sort -f
} > "$STAGE/requirements.lock"
echo "$PY_VERSION" > "$STAGE/PYTHON_VERSION"

(cd "$STAGE" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
tar -C "$WORK" -czf "$REPO/$NAME.tar.gz" "$NAME"
sha256sum "$REPO/$NAME.tar.gz"
echo "bundle: $REPO/$NAME.tar.gz ($(ls "$STAGE/wheels" | wc -l) wheels)"
