# M0 并发扫描汇总

- 日期：2026-12-07
- 硬件：Tesla T4 15GB，driver 580.196.07
- 模型：JunHowie/Qwen3-8B-GPTQ-Int4，服务名 `qwen3-8b`
- 服务：vLLM 0.10.2，`VLLM_ATTENTION_BACKEND=TRITON_ATTN_VLLM_V1`，`--max-num-seqs 16`，`--max-num-batched-tokens 8192`，`--max-model-len 8192`
- 压测口径：闭式固定并发；并发点 1/2/4/8/16/32；每点 100 请求；输入约 495 token；输出 128 token；TTFT SLO 2000ms

## 结果

| 并发 | 成功率 | TTFT P95 (ms) | TPOT 均值 (ms) | 输出吞吐 (tok/s) | 请求吞吐 (req/s) | Goodput |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 100.0% | 66.1 | 24.4 | 40.4 | 0.32 | 100 (100.0%) |
| 2 | 100.0% | 131.2 | 27.3 | 71.7 | 0.56 | 100 (100.0%) |
| 4 | 100.0% | 238.2 | 33.3 | 115.6 | 0.90 | 100 (100.0%) |
| 8 | 100.0% | 461.8 | 47.6 | 157.0 | 1.23 | 100 (100.0%) |
| 16 | 100.0% | 1029.2 | 84.6 | 174.7 | 1.36 | 100 (100.0%) |
| 32 | 100.0% | 11808.8 | 84.9 | 176.0 | 1.37 | 16 (16.0%) |

## 参数推导

- 峰值输出吞吐：176.0 tok/s。
- 按“达到峰值 95% 的第一个并发点”判定吞吐平台：并发 16。
- `AdmissionConfig.max_inflight = floor(16 * 0.8) = 12`。
- 正式扫描实例报告 GPU KV blocks = 2987（KV cache 约 47,792 tokens）。
- `AdmissionConfig.min_free_kv_blocks = ceil(2987 * 10%) = 299`。
- `BatchConfig.max_batch_size = 16`，与引擎 `--max-num-seqs 16` 对齐。
- `BatchConfig.max_batch_tokens = 8192`，与引擎 `--max-num-batched-tokens 8192` 对齐。
- `BatchConfig.max_wait_ms = 50`，采用手册给出的初始上限，本次扫描不直接测量该参数。

## 注意

- 本机 T4 无法容纳 FP16 Qwen3-8B，因此基线使用 GPTQ-Int4；结果不能直接外推到 FP16 或更大显存 GPU。
- vLLM 的可用 KV block 数会随启动时显存剖析结果变化；上线后应按引擎 `/metrics` 继续校准 `min_free_kv_blocks`。
- `c*.json` / `c*.md` 是每个并发点的原始结果。
