#!/usr/bin/env bash
# [历史基线配置] 启动 Qwen3-8B-GPTQ-Int4 本地 vLLM 服务。
#
# 当前默认 <=8B 合规配置已提供 serve_qwen3_awq_vllm.sh（Qwen/Qwen3-8B-AWQ）。
# 本脚本保留用于复现历史归档 T4 GPTQ-Int4 基准数据，或作为回退路径。
#
# 为什么需要脚本：T4 上的后端、dtype、chat template 都是质量关键参数，
# 手工漏一个就会出现“吞吐正常但输出全是感叹号”的假可用状态。
#
# 环境变量：
#   QWEN3_MODEL_PATH  模型路径或 HuggingFace id，默认 JunHowie/Qwen3-8B-GPTQ-Int4
#   VLLM_BIN          vllm 可执行文件，默认从 PATH 查找
#   VLLM_PORT         服务端口，默认 8091
#   VLLM_SERVED_MODEL_NAME 对外模型名，默认 qwen3-8b（切回时 LLM_MODEL 也要改成同名）
# 注意：本脚本的 TRITON_ATTN_VLLM_V1 与自定义 chat template 对应旧版 vLLM
#   （历史归档记录为 v0.10.x 时代）。在 vLLM >= 0.17.0 上复用前需同步调整后端枚举与模板，
#   且新版未在本项目 T4 实卡重新验证（untested on T4 SM75）。

set -euo pipefail

HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
MODEL=${QWEN3_MODEL_PATH:-JunHowie/Qwen3-8B-GPTQ-Int4}
VLLM=${VLLM_BIN:-vllm}
PORT=${VLLM_PORT:-8091}
SERVED=${VLLM_SERVED_MODEL_NAME:-qwen3-8b}
ATTN=${VLLM_ATTENTION_BACKEND:-TRITON_ATTN_VLLM_V1}

# T4 计算能力 7.5 不支持 FlashAttention-2；TRITON 是已验证最快的可用 V1 后端。
# fp16 是 T4 的硬性约束（bf16 需要计算能力 8.0）。chat template 见同目录注释。
exec env VLLM_ATTENTION_BACKEND="$ATTN" "$VLLM" serve "$MODEL" \
  --served-model-name "$SERVED" \
  --host 127.0.0.1 \
  --port "$PORT" \
  --max-model-len 8192 \
  --gpu-memory-utilization 0.90 \
  --enable-prefix-caching \
  --max-num-seqs 16 \
  --max-num-batched-tokens 8192 \
  --dtype float16 \
  --chat-template "$HERE/qwen3-simple-chat.jinja"
