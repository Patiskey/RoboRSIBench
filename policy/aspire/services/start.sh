#!/usr/bin/env bash
# Use one process per provider. The evaluation server does not launch services.
set -euo pipefail
here="$(cd -- "$(dirname -- "$0")" && pwd)"
root="${ASPIRE_HOME:-$(cd "$here/../../../../.." && pwd)/.cache/aspire}"
case "${1:-}" in
    sam3) env_name=sam3 ;;
    contact_graspnet) env_name=graspnet ;;
    *) echo "Usage: $0 sam3|contact_graspnet [--gpu N] [--checkpoint FILE]" >&2; exit 2 ;;
esac
if [[ "${ASPIRE_FROZEN:-0}" == 1 ]]; then
    unset PYTHONPATH
    runtime="$root/$env_name"
else
    export PYTHONPATH="$root/deps"
    runtime="$root/runtime"
fi
export PYTHONDONTWRITEBYTECODE=1
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-4}"
exec "$runtime/bin/python" -u "$here/serve.py" --source "$root/source" "$@"
