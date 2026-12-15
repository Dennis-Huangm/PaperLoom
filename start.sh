#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
python=$PWD/.venv-linux/bin/python
[[ -x "$python" && -f config.yaml ]] || { echo 'Run bash setup.sh first.' >&2; exit 1; }
if [[ ${1:-} == --low-memory ]]; then
    export PAPERLOOM_LOW_MEMORY=1
    shift
fi
[[ $# == 0 ]] || { echo 'Usage: bash start.sh [--low-memory]' >&2; exit 2; }
port=${PAPERLOOM_PORT:-8000}
[[ $port =~ ^[1-9][0-9]{0,4}$ && $port -le 65535 ]] || { echo 'Invalid PAPERLOOM_PORT' >&2; exit 2; }
# Two malloc arenas keep the threaded service from holding fragmented memory. Set
# here for every start, because low-memory mode can also be switched on in settings.
export MALLOC_ARENA_MAX=${MALLOC_ARENA_MAX:-2}
# Avoid keeping a second Python interpreter resident for the GUI supervisor.
while true; do
    status=0
    "$python" -m paperloom.runtime.gui_process "$PWD/config.yaml" "$port" || status=$?
    [[ $status == 75 ]] || exit "$status"
done
