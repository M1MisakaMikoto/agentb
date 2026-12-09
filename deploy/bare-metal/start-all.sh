#!/usr/bin/env bash
# Start upstream-tools MCP, RAG worker and AgentB API from one setting file.
#
# Usage from repository root:
#   AGENTB_SETTING_FILE=/etc/agentb/setting.json bash deploy/bare-metal/start-all.sh
#
# Prerequisites: Python virtualenv has requirements.txt + gunicorn/psutil,
# MySQL/Redis are ready, LibreOffice is installed, and setting.json is complete.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VENV_PYTHON="${AGENTB_VENV_PYTHON:-$REPO_ROOT/.venv/bin/python}"
SETTING_FILE="${AGENTB_SETTING_FILE:-$REPO_ROOT/setting.json}"

fail() {
  echo "[start-all] $*" >&2
  exit 1
}

[ -x "$VENV_PYTHON" ] || fail "Python virtualenv is unavailable: $VENV_PYTHON"
[ -f "$SETTING_FILE" ] || fail "AgentB setting file does not exist: $SETTING_FILE"
"$VENV_PYTHON" -c "import gunicorn" >/dev/null 2>&1 || fail "gunicorn is not installed"

export AGENTB_SETTING_FILE="$SETTING_FILE"
export AGENTB_MCP_HOST="${AGENTB_MCP_HOST:-0.0.0.0}"
export AGENTB_MCP_PORT="${AGENTB_MCP_PORT:-8181}"

PIDS=()
NAMES=()

start() {
  local name="$1"
  local cwd="$2"
  shift 2
  echo "[start-all] starting ${name}: $*"
  ( cd "$cwd" && exec "$@" ) &
  PIDS+=("$!")
  NAMES+=("$name")
}

shutdown() {
  local index
  echo "[start-all] stopping services"
  for index in "${!PIDS[@]}"; do
    echo "[start-all] stopping ${NAMES[$index]} (pid=${PIDS[$index]})"
    kill "${PIDS[$index]}" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}

trap shutdown INT TERM EXIT

start "mcp" "$REPO_ROOT/WorkBranch" "$VENV_PYTHON" -m mcp_servers.upstream_tools.server
start "rag-worker" "$REPO_ROOT/WorkBranch" "$VENV_PYTHON" -m rag.worker
start "api" "$REPO_ROOT/WorkBranch/backend" "$VENV_PYTHON" -m gunicorn app:app -c gunicorn.conf.py

echo "[start-all] setting file: ${AGENTB_SETTING_FILE}"
echo "[start-all] mcp endpoint: ${AGENTB_MCP_HOST}:${AGENTB_MCP_PORT}/mcp (health: /healthz)"
echo "[start-all] api bind: ${GUNICORN_BIND:-0.0.0.0:8000}"

status=0
wait -n || status=$?
echo "[start-all] a service exited (status=${status}), stopping the rest"
exit "$status"
