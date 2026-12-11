#!/usr/bin/env bash
# Install Errai Signals from a bundle made by deploy/make_offline_bundle.sh. Needs no network.
#
#   tar xzf errai-signals-<version>-py3.12-linux_x86_64.tar.gz
#   cd errai-signals-<version>-py3.12-linux_x86_64
#   deploy/install_offline.sh [venv-directory]          # default: ./venv
#
# Steps: check every file against SHA256SUMS, check the Python version matches the bundle, create a
# virtual environment, install only from ./wheels (pip never contacts an index), then run the test
# suite on this machine. The install counts as done only if every test passes.
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
VENV="${1:-$HERE/venv}"
cd "$HERE"

echo "1/4 checking files against SHA256SUMS"
sha256sum --quiet -c SHA256SUMS

echo "2/4 checking Python"
WANT="$(cat PYTHON_VERSION)"
PYTHON="${PYTHON:-python$WANT}"
command -v "$PYTHON" >/dev/null || PYTHON=python3
HAVE="$("$PYTHON" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
if [ "$HAVE" != "$WANT" ]; then
    echo "this bundle is for Python $WANT; $PYTHON is $HAVE. Set PYTHON=/path/to/python$WANT or build a bundle for $HAVE." >&2
    exit 1
fi

echo "3/4 installing from ./wheels only"
"$PYTHON" -m venv "$VENV"
PIP_CONFIG_FILE=/dev/null "$VENV/bin/python" -m pip install --quiet --no-index --find-links "$HERE/wheels" -r requirements.lock

echo "4/4 running the test suite on this machine"
"$VENV/bin/python" -m pytest -q -p no:cacheprovider tests

echo "installed: $VENV/bin/python -m errai_signals --help   (run from $HERE, or add it to PYTHONPATH)"
