#!/usr/bin/env bash
set -euo pipefail

if [[ "${1:-}" == -m && "${2:-}" == plugin.dataset.lerobot_stream ]]; then
    shift 2
    set -- -m plugin.RoboRSIBench.script.rollout_video "$@"
fi
exec "$ROBORSIBENCH_ROLLOUT_LEROBOT_PYTHON" "$@"
