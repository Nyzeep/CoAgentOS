#!/usr/bin/env bash
# Linux GPU 一键全栈启动脚本：依赖检查 → 模型下载(可选) → AIOS 配置 → vLLM → AIOS 内核 → CoAgentOS Studio
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

COAGENT_DIR="${COAGENT_DIR:-$REPO_ROOT/.coagent}"
export UV_CACHE_DIR="$COAGENT_DIR/cache/uv"
export PIP_CACHE_DIR="$COAGENT_DIR/cache/pip"
export HF_HOME="$COAGENT_DIR/cache/huggingface"
export MODELSCOPE_CACHE="$COAGENT_DIR/cache/modelscope"
mkdir -p "$COAGENT_DIR/models" "$COAGENT_DIR/logs" "$COAGENT_DIR/aios-root"

MODEL_ID="${MODEL_ID:-qwen3.5-9b-w4a16}"
MODEL_SOURCE="${MODEL_SOURCE:-modelscope}"
SERVED_MODEL="${LLM_MODEL:-qwen3.5-9b}"
VLLM_PORT="${VLLM_PORT:-8091}"
AIOS_PORT="${AIOS_PORT:-8000}"
STUDIO_HOST="${STUDIO_HOST:-0.0.0.0}"
STUDIO_PORT="${STUDIO_PORT:-7860}"

if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
  PY="$REPO_ROOT/.venv/bin/python"
else
  echo "[1/5] 安装完整依赖 (uv sync)..."
  python3 "$REPO_ROOT/scripts/setup_env.py" --mode full
  PY="$REPO_ROOT/.venv/bin/python"
fi

MODEL_PATH="${QWEN35_MODEL_PATH:-}"
if [[ -z "$MODEL_PATH" ]]; then
  echo "[2/5] 检查/下载模型 ($MODEL_ID via $MODEL_SOURCE)..."
  "$PY" "$REPO_ROOT/scripts/download_model.py" "$MODEL_ID" --source "$MODEL_SOURCE"
  MODEL_PATH="$(ls -dt "$COAGENT_DIR"/models/* | head -n 1)"
fi

echo "[3/5] 渲染 AIOS 配置..."
export LLM_MODEL="$SERVED_MODEL"
export LLM_BASE_URL="http://127.0.0.1:${VLLM_PORT}/v1"
export LLM_API_KEY="${LLM_API_KEY:-sk-local}"
export CEREBRUM_KERNEL_URL="http://127.0.0.1:${AIOS_PORT}"
"$PY" "$REPO_ROOT/scripts/setup_env.py" --render-config \
  --model "$LLM_MODEL" --base-url "$LLM_BASE_URL" --api-key "$LLM_API_KEY" \
  --storage-dir "$COAGENT_DIR/aios-root"

echo "[4/5] 启动 vLLM 与 AIOS 内核（日志位于 $COAGENT_DIR/logs/）..."
if [[ "$SERVED_MODEL" == *"qwen3-8b"* ]]; then
  QWEN3_MODEL_PATH="$MODEL_PATH" VLLM_PORT="$VLLM_PORT" VLLM_SERVED_MODEL_NAME="$SERVED_MODEL" \
    bash "$REPO_ROOT/sysdoctor/profiles/serve_qwen3_vllm.sh" > "$COAGENT_DIR/logs/vllm.log" 2>&1 &
else
  QWEN35_MODEL_PATH="$MODEL_PATH" VLLM_PORT="$VLLM_PORT" VLLM_SERVED_MODEL_NAME="$SERVED_MODEL" \
    bash "$REPO_ROOT/sysdoctor/profiles/serve_qwen35_vllm.sh" > "$COAGENT_DIR/logs/vllm.log" 2>&1 &
fi
VLLM_PID=$!

(cd "$REPO_ROOT/AIOS" && "$PY" runtime/launch.py) > "$COAGENT_DIR/logs/aios.log" 2>&1 &
AIOS_PID=$!

cleanup() {
  echo "[CoAgentOS] 正在停止后台服务..."
  kill "$AIOS_PID" "$VLLM_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "[5/5] 启动 CoAgentOS Studio: http://${STUDIO_HOST}:${STUDIO_PORT}"
exec "$PY" -m sysdoctor_core.studio --host "$STUDIO_HOST" --port "$STUDIO_PORT"
