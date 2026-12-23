#!/usr/bin/env bash
# [默认合规配置] 启动 Qwen3-8B-AWQ（<=8B INT4）本地 vLLM 服务。
#
# 选型说明：
#   - 赛题原文约定端侧模型规模为 7B/8B；Qwen/Qwen3-8B-AWQ 为当前默认合规主力模型。
#   - Tesla T4（SM75, 16GB）不支持 bf16 张量核与 FlashAttention-2，默认使用
#     --dtype half 与 TRITON_ATTN，并开启 --enable-prefix-caching 复用公共系统前缀。
#   - 默认通过 --default-chat-template-kwargs 关闭思考链以降低结构化诊断延迟；
#     若所用旧版 vLLM 不支持该参数，可设 DISABLE_DEFAULT_CTK=1 并改由客户端
#     SD_NO_THINK=1 注入 /no_think 软开关（或使用同目录 serve_qwen3_vllm.sh 回退）。
#   - 在 Ampere/Ada/Hopper 等新卡上可按需设 VLLM_EXTRA_ARGS="--quantization awq_marlin"
#     以启用 Marlin 内核；T4（SM75）建议保持默认自动选择并在实卡验证。
#
# 依赖：vLLM >= 0.17.0（旧版需同步调整 VLLM_ATTENTION_BACKEND 枚举与思考开关参数）。
# 环境变量：
#   QWEN3_AWQ_MODEL_PATH        模型路径或 HuggingFace ID，默认 Qwen/Qwen3-8B-AWQ
#   VLLM_BIN                    vllm 可执行文件，默认从 PATH 查找
#   VLLM_PORT                   服务端口，默认 8091
#   VLLM_SERVED_MODEL_NAME      对外模型名，默认 qwen3-8b
#   VLLM_MAX_MODEL_LEN          默认 8192（SysDoctor 单轮 prompt 约 1~2K token）
#   VLLM_MAX_NUM_SEQS           默认 8（4 路 Analyst 并发 + 余量）
#   VLLM_MAX_BATCHED_TOKENS     默认 4096
#   VLLM_GPU_MEMORY_UTILIZATION 默认 0.88
#   VLLM_DTYPE                  默认 half（T4 兼容 fp16）
#   VLLM_ATTENTION_BACKEND      默认 TRITON_ATTN
#   DISABLE_DEFAULT_CTK=1       旧版 vLLM 不支持 --default-chat-template-kwargs 时关闭
#   VLLM_EXTRA_ARGS             可选附加参数（按空格拆分）

set -euo pipefail

MODEL=${QWEN3_AWQ_MODEL_PATH:-Qwen/Qwen3-8B-AWQ}
VLLM=${VLLM_BIN:-vllm}
PORT=${VLLM_PORT:-8091}
SERVED=${VLLM_SERVED_MODEL_NAME:-qwen3-8b}
MAX_LEN=${VLLM_MAX_MODEL_LEN:-8192}
MAX_SEQS=${VLLM_MAX_NUM_SEQS:-8}
MAX_BATCHED=${VLLM_MAX_BATCHED_TOKENS:-4096}
GPU_UTIL=${VLLM_GPU_MEMORY_UTILIZATION:-0.88}
DTYPE=${VLLM_DTYPE:-half}
ATTN=${VLLM_ATTENTION_BACKEND:-TRITON_ATTN}

export VLLM_ATTENTION_BACKEND="$ATTN"

ARGS=(
  serve "$MODEL"
  --served-model-name "$SERVED"
  --host 127.0.0.1
  --port "$PORT"
  --max-model-len "$MAX_LEN"
  --gpu-memory-utilization "$GPU_UTIL"
  --enable-prefix-caching
  --max-num-seqs "$MAX_SEQS"
  --max-num-batched-tokens "$MAX_BATCHED"
  --dtype "$DTYPE"
)

if [ "${DISABLE_DEFAULT_CTK:-0}" != "1" ]; then
  ARGS+=(--default-chat-template-kwargs '{"enable_thinking": false}')
fi

if [ -n "${VLLM_EXTRA_ARGS:-}" ]; then
  # shellcheck disable=SC2206
  EXTRA_ARR=( ${VLLM_EXTRA_ARGS} )
  ARGS+=("${EXTRA_ARR[@]}")
fi

exec "$VLLM" "${ARGS[@]}"
