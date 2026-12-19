#!/usr/bin/env bash
# 启动比赛统一使用的 Qwen3-8B-GPTQ-Int4 本地 vLLM 服务。
#
# 为什么需要脚本：T4 上的后端、dtype、chat template 都是质量关键参数，
# 手工漏一个就会出现“吞吐正常但输出全是感叹号”的假可用状态。
#
# 环境变量：
#   QWEN3_MODEL_PATH  模型路径或 HuggingFace id，默认 JunHowie/Qwen3-8B-GPTQ-Int4
#   VLLM_BIN          vllm 可执行文件，默认从 PATH 查找
#   VLLM_PORT         服务端口，默认 8091

set -euo pipefail

HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
MODEL=${QWEN3_MODEL_PATH:-JunHowie/Qwen3-8B-GPTQ-Int4}
VLLM=${VLLM_BIN:-vllm}
PORT=${VLLM_PORT:-8091}

# T4 计算能力 7.5 不支持 FlashAttention-2；TRITON 是已验证最快的可用 V1 后端。
# fp16 是 T4 的硬性约束（bf16 需要计算能力 8.0）。chat template 见同目录注释。
exec env VLLM_ATTENTION_BACKEND=TRITON_ATTN_VLLM_V1 "$VLLM" serve "$MODEL" \
  --served-model-name qwen3-8b \
  --host 127.0.0.1 \
  --port "$PORT" \
  --max-model-len 8192 \
  --gpu-memory-utilization 0.90 \
  --enable-prefix-caching \
  --max-num-seqs 16 \
  --max-num-batched-tokens 8192 \
  --dtype float16 \
  --chat-template "$HERE/qwen3-simple-chat.jinja"
