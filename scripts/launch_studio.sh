#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

COAGENT_DIR="${COAGENT_DIR:-$REPO_ROOT/.coagent}"
export UV_CACHE_DIR="$COAGENT_DIR/cache/uv"
export PIP_CACHE_DIR="$COAGENT_DIR/cache/pip"
export HF_HOME="$COAGENT_DIR/cache/huggingface"
export MODELSCOPE_CACHE="$COAGENT_DIR/cache/modelscope"
export PYTHONUTF8=1

mkdir -p "$UV_CACHE_DIR" "$PIP_CACHE_DIR" "$HF_HOME" "$MODELSCOPE_CACHE" "$COAGENT_DIR/models" "$COAGENT_DIR/logs"

HOST="${STUDIO_HOST:-127.0.0.1}"
PORT="${STUDIO_PORT:-7860}"

if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
  PY="$REPO_ROOT/.venv/bin/python"
elif [[ -x "$COAGENT_DIR/venv/bin/python" ]]; then
  PY="$COAGENT_DIR/venv/bin/python"
else
  echo "[CoAgentOS] 初始化轻量隔离环境 (.coagent/venv)..."
  python3 "$REPO_ROOT/scripts/setup_env.py" --mode studio
  PY="$COAGENT_DIR/venv/bin/python"
fi

echo "[CoAgentOS] 启动 Studio: http://${HOST}:${PORT}"
exec "$PY" -m sysdoctor_core.studio --host "$HOST" --port "$PORT"
