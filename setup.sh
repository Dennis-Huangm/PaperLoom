#!/usr/bin/env bash
# Install only inside the project, keeping any Windows .venv intact.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
[[ $(uname -s) == Linux ]] || { echo 'This installer requires Linux.' >&2; exit 1; }
python=${PYTHON:-python3}
envdir=$PWD/.venv-linux
if [[ ! -x "$envdir/bin/python" ]]; then
    if ! command -v "$python" >/dev/null 2>&1; then
        echo "Missing $python. On Ubuntu/Debian: sudo apt-get update && sudo apt-get install -y python3 python3-venv ca-certificates curl" >&2
        exit 1
    fi
    if ! "$python" -c 'import venv, ensurepip' 2>/dev/null; then
        echo "Missing Python venv/ensurepip support for '$python'. On Ubuntu/Debian: sudo apt-get update && sudo apt-get install -y python3-venv ca-certificates curl" >&2
        exit 1
    fi
    if "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
        "$python" -m venv "$envdir"
    else
        # Ubuntu 22.04 ships Python 3.10. Leave its system interpreter untouched.
        "$python" -m venv .bootstrap
        .bootstrap/bin/python -m pip install --disable-pip-version-check --no-cache-dir 'uv>=0.9,<1'
        export UV_PYTHON_INSTALL_DIR="$PWD/.python"
        .bootstrap/bin/uv python install 3.12 --no-bin --no-cache
        .bootstrap/bin/uv venv --python 3.12 --managed-python "$envdir"
    fi
fi
if [[ -x .bootstrap/bin/uv ]]; then
    export UV_CONCURRENT_BUILDS=1 UV_CONCURRENT_INSTALLS=1 UV_CONCURRENT_DOWNLOADS=2
    .bootstrap/bin/uv pip install --python "$envdir/bin/python" --no-cache -c requirements/linux-constraints.txt -e '.[gui]'
else
    "$envdir/bin/python" -m pip install --no-cache-dir -c requirements/linux-constraints.txt -e '.[gui]'
fi
[[ -e config.yaml ]] || cp config.example.yaml config.yaml
[[ -e .env ]] || cp .env.example .env
chmod 600 config.yaml .env
"$envdir/bin/python" -m paperloom doctor
if [[ -f scripts/linux/migrate.py ]]; then
    "$envdir/bin/python" scripts/linux/migrate.py --auto
fi
echo 'Ready. Run bash start.sh or bash start.sh --low-memory.'
