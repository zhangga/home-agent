#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH=src
if [[ "${1:-}" == "prepare" ]]; then
  if [[ $# -ne 1 ]]; then
    echo "用法为 ./scripts/speakers.sh prepare" >&2
    exit 2
  fi
  exec .venv/bin/python -m home_agent.eres2net --prepare
fi
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
exec .venv/bin/python -m home_agent.speaker_setup "$@"
