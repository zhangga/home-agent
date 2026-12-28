#!/usr/bin/env bash
set -euo pipefail

LABEL="com.home-agent.asr"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
DOMAIN="gui/$(id -u)"
LOG_DIR="$ROOT/logs"
UDP_PORT="${HOME_AGENT_UDP_PORT:-12345}"

usage() {
  cat <<EOF
Usage: $(basename "$0") <install|admin|no-admin|uninstall|restart|status|logs>

  admin / no-admin   Enable / disable the local dashboard (127.0.0.1:8765)
                     without replacing other LaunchAgent settings.

Environment overrides (used during install):
  HOME_AGENT_UDP_PORT      UDP listening port (default: 12345)
  HOME_AGENT_HOTWORDS      Path to local hotwords file (default: .local/hotwords.txt)
  HOME_AGENT_ASR_BACKEND   ASR backend: auto, mlx, or funasr (default: auto)
  HOME_AGENT_ASR_MODEL     ASR model repo/name (default: mlx-community/Qwen3-ASR-1.7B-4bit)
  HOME_AGENT_ASR_LANGUAGE  Language hint for MLX models (default: zh)
EOF
}

cmd="${1:-}"
case "$cmd" in
  install|admin|no-admin)
    cd "$ROOT"
    exec env PYTHONPATH="$ROOT/src" "$ROOT/.venv/bin/python" -m home_agent.admin_service "$cmd"
    ;;
  uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "Stopped and removed $LABEL"
    ;;
  restart)
    launchctl kickstart -k "$DOMAIN/$LABEL"
    echo "Restarted $LABEL"
    ;;
  status)
    if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
      launchctl print "$DOMAIN/$LABEL" | grep -E 'state =|pid =|last exit code|runs =' || true
    else
      echo "$LABEL is not loaded."
    fi
    echo "--- UDP :${UDP_PORT} ---"
    lsof -nP -iUDP:"${UDP_PORT}" 2>/dev/null || echo "(nothing listening)"
    echo "--- Recent stdout ---"
    tail -n 10 "$LOG_DIR/asr.out.log" 2>/dev/null || echo "(no log yet)"
    ;;
  logs)
    tail -f "$LOG_DIR/asr.out.log" "$LOG_DIR/asr.err.log"
    ;;
  *)
    usage
    exit 1
    ;;
esac
