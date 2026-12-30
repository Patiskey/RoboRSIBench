#!/usr/bin/env bash
# Launch upstream Fast-RUA shared SAM3 segmentation server on ports.json["sam3"].
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
POLICY_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
SAM3_SERVER="$POLICY_DIR/upstream/harness/services/sam3_server.py"

CHECKPOINT=""
GPU="0"
PYTHON_BIN="${PYTHON_BIN:-python3}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --checkpoint) CHECKPOINT="$2"; shift 2 ;;
    --gpu) GPU="$2"; shift 2 ;;
    --python) PYTHON_BIN="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

PORT="$(python3 -c "import json; print(json.load(open('$POLICY_DIR/ports.json'))['sam3'])")"
export CUDA_VISIBLE_DEVICES="$GPU"
if [[ -n "$CHECKPOINT" ]]; then
  export SAM3_CHECKPOINT="$CHECKPOINT"
fi

exec "$PYTHON_BIN" "$SAM3_SERVER" --host 127.0.0.1 --port "$PORT"
