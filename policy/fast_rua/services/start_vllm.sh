#!/usr/bin/env bash
# Launch local vLLM serving a Fast-RUA open checkpoint on ports.json["vllm"].
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
POLICY_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
UPSTREAM_SERVE="$POLICY_DIR/upstream/serving/serve_vllm.sh"

MODEL_PATH=""
SPEC_METHOD="none"
DRAFT_MODEL=""
GPU="0"
SERVED_NAME="fast-rua-qwen27b"
MAX_IMAGES="48"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model) MODEL_PATH="$2"; shift 2 ;;
    --spec-method) SPEC_METHOD="$2"; shift 2 ;;
    --draft-model) DRAFT_MODEL="$2"; shift 2 ;;
    --gpu) GPU="$2"; shift 2 ;;
    --served-name) SERVED_NAME="$2"; shift 2 ;;
    --max-images) MAX_IMAGES="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$MODEL_PATH" ]]; then
  echo "Usage: $0 --model <checkpoint_path_or_hf_id> [--spec-method dflash|none] [--draft-model <dir>] [--gpu 0]" >&2
  exit 2
fi

PORT="$(python3 -c "import json; print(json.load(open('$POLICY_DIR/ports.json'))['vllm'])")"
export MODEL_PATH
export SERVED_NAME
export HOST="127.0.0.1"
export PORT
export SPEC_METHOD
export DRAFT_MODEL
export CUDA_VISIBLE_DEVICES="$GPU"
export MAX_IMAGES
export ENABLE_THINKING="false"

exec bash "$UPSTREAM_SERVE"
