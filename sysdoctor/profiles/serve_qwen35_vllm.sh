#!/usr/bin/env bash
# 启动当前推荐的阿里小模型 Qwen3.5-9B（W4A16 / INT4）本地 vLLM 服务。
#
# 选型依据（2026-12 调研，详见 docs/OPTIMIZATION-2026-12.md）：
#   - Qwen3.5 小模型系列（2026-03）包含 0.8B/2B/4B/9B，9B 为旗舰小模型；
#     MMLU-Pro 82.5、GPQA Diamond 81.7、IFEval 91.5、BFCL-V4 66.1、C-Eval 88.2，
#     Apache-2.0，原生 262K 上下文，支持非思考模式。
#   - T4 16GB 上 FP16 约需 20GB 以上，必须使用 W4A16/AWQ INT4 量化；
#     RedHatAI W4A16 语言模型约 9.35 GiB（GDN/Embedding/LM Head 仍为 16 位）。
#   - Qwen3.5 结构为 GDN + 全注意力混合，T4(SM75) 上 GDN 的 Triton/FLA 内核
#     需要实卡验证；若启动失败或不稳定，可回退：
#       1) Qwen3.5-4B（QWEN35_MODEL_PATH=RedHatAI/Qwen3.5-4B-quantized.w4a16）；
#       2) 已验证的 Qwen3-8B 脚本 sysdoctor/profiles/serve_qwen3_vllm.sh。
#
# 依赖：vLLM >= 0.17（架构支持起点；本脚本参数按 2026-12 的 0.35.0 编写，
# 旧版本可能不支持 --language-model-only / --default-chat-template-kwargs 等参数）。
# 环境变量：
#   QWEN35_MODEL_PATH  模型路径/HF id，默认 RedHatAI/Qwen3.5-9B-quantized.w4a16
#   VLLM_BIN           vllm 可执行文件，默认从 PATH 查找
#   VLLM_PORT          服务端口，默认 8091
#   VLLM_SERVED_MODEL_NAME  对外模型名，默认 qwen3.5-9b
#   VLLM_MAX_MODEL_LEN 默认 8192（本系统单轮 prompt 约 1~2K token）
#   VLLM_MAX_NUM_SEQS  默认 8（4 路 Analyst 并行 + 余量）
#   VLLM_MAX_BATCHED_TOKENS 默认 4096
#   VLLM_GPU_MEMORY_UTILIZATION 默认 0.85（T4 首跑保守值）
#   VLLM_ATTENTION_BACKEND 默认 TRITON_ATTN（T4 不支持 FlashAttention-2）
#   VLLM_DTYPE 默认 half（T4 不支持 bf16 张量核）
#   CUDA_COMPAT=1 时为旧驱动（如 T4 R535）开启 CUDA 兼容模式；需按 vLLM 文档
#     把 CUDA 13.2 的 compat 目录放到 LD_LIBRARY_PATH 最前。

set -euo pipefail

HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
MODEL=${QWEN35_MODEL_PATH:-RedHatAI/Qwen3.5-9B-quantized.w4a16}
VLLM=${VLLM_BIN:-vllm}
PORT=${VLLM_PORT:-8091}
SERVED=${VLLM_SERVED_MODEL_NAME:-qwen3.5-9b}
MAX_LEN=${VLLM_MAX_MODEL_LEN:-8192}
MAX_SEQS=${VLLM_MAX_NUM_SEQS:-8}
MAX_BATCHED=${VLLM_MAX_BATCHED_TOKENS:-4096}
GPU_UTIL=${VLLM_GPU_MEMORY_UTILIZATION:-0.85}
DTYPE=${VLLM_DTYPE:-half}
ATTN=${VLLM_ATTENTION_BACKEND:-TRITON_ATTN}

# Qwen3.5 官方已移除 /no_think 软开关，用服务端默认 chat template 参数关闭思考；
# 请求侧无需（也无处）传 enable_thinking。--language-model-only 跳过视觉塔，把显存让给 KV。
export VLLM_ATTENTION_BACKEND="$ATTN"
if [ "${CUDA_COMPAT:-0}" = "1" ]; then
  export VLLM_ENABLE_CUDA_COMPATIBILITY=1
  # 只设环境变量不够：glibc 在 exec 前读取 LD_LIBRARY_PATH，必须把
  # CUDA compat 目录放到最前面（路径可用 CUDA_COMPAT_DIR 覆盖）。
  compat_dir=${CUDA_COMPAT_DIR:-/usr/local/cuda/compat}
  if [ -d "$compat_dir" ]; then
    export LD_LIBRARY_PATH="$compat_dir${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  else
    echo "WARN: CUDA_COMPAT=1 但未找到 $compat_dir；请安装 cuda-compat-13-2 或设置 CUDA_COMPAT_DIR" >&2
  fi
fi

exec "$VLLM" serve "$MODEL" \
  --served-model-name "$SERVED" \
  --host 127.0.0.1 \
  --port "$PORT" \
  --max-model-len "$MAX_LEN" \
  --gpu-memory-utilization "$GPU_UTIL" \
  --enable-prefix-caching \
  --max-num-seqs "$MAX_SEQS" \
  --max-num-batched-tokens "$MAX_BATCHED" \
  --dtype "$DTYPE" \
  --language-model-only \
  --default-chat-template-kwargs '{"enable_thinking": false}'
