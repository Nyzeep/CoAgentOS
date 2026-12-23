#!/usr/bin/env bash
# [可选升级配置 · 非默认] 启动 Qwen3.5-9B（W4A16 / INT4）本地 vLLM 服务。
#
# 注意：
#   - 当前 <=8B 默认合规配置为 sysdoctor/profiles/serve_qwen3_awq_vllm.sh（Qwen/Qwen3-8B-AWQ）。
#   - 9B 属于可选升级路径，提交前请先确认具体赛题原文是否限定 7B/8B 端侧规模。
#   - Qwen3.5 结构为 GDN + 全注意力混合，T4（SM75）上的 GDN/FLA Triton 内核尚未在
#     本项目实卡验证（untested on T4 SM75）；若启动失败或输出异常，请回退：
#       1) 默认合规脚本 sysdoctor/profiles/serve_qwen3_awq_vllm.sh；
#       2) Qwen3.5-4B（QWEN35_MODEL_PATH=RedHatAI/Qwen3.5-4B-quantized.w4a16）；
#       3) 历史归档 GPTQ 基线 sysdoctor/profiles/serve_qwen3_vllm.sh。
#
# 选型说明（详见 docs/OPTIMIZATION-2026-12.md）：
#   - Qwen3.5 小模型系列（2026-03）包含 0.8B/2B/4B/9B，9B 为该系列旗舰；
#     T4 16GB 上 FP16 约需 20GB 以上，需使用 W4A16/AWQ INT4 量化。
#
# 依赖：vLLM >= 0.17.0（旧版本可能不支持 --language-model-only 或
# --default-chat-template-kwargs 等参数）。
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
