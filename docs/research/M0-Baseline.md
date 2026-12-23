# M0 基线测量手册

> 目标：在写调度器之前，先用同一把尺子量出单个 8B 端点的真实能力。
> 产出：一张"并发 → 延迟/吞吐/成功率"的表，以及一组能直接填进内核配置的数字。
> 工具：`hive/bench/loadgen.py`（压测器）+ `hive/bench/mock_server.py`（离线自测）。

---

## 1. 为什么先测引擎，不先测 AIOS

AIOS 的 `/query` 不是 OpenAI 兼容接口，压测器需要单独适配；更重要的是，
**AIOS 的数字会混入它自己的调度开销**，无法回答"这台机器最多能跑多少 agent"。

所以 M0 分两步：

| 步骤 | 被测对象 | 回答的问题 |
|---|---|---|
| M0-a | vLLM / SGLang 的 `/v1` | 引擎本身的吞吐、TTFT 拐点、并发上限 |
| M0-b | AIOS 内核（后续适配） | 内核额外引入多少延迟；优化前后的对比 |

本手册只覆盖 M0-a。M0-b 等内核改造完成后再补。

---

## 2. 先用 mock 自测（不需要 GPU）

任何机器 clone 下来都能跑，用来确认"测量工具本身没坏"。

```bash
cd /workspace
uv sync

# 终端 A：起一个假服务（16 token，每 token 2ms）
uv run python -m hive.bench.mock_server --port 8099 --tokens 16 --delay-ms 2

# 终端 B：压它
uv run python -m hive.bench.loadgen \
  --base-url http://127.0.0.1:8099/v1 \
  --model mock-model \
  --concurrency 4 --requests 8 --max-tokens 16 --prompt-chars 200
```

预期：成功率 100%，`token_source=usage`，TPOT 约 2ms，
输出吞吐随并发线性增长（mock 没有真实的批处理，只验证测量链路）。

也可以直接跑单元测试，它会自动起停 mock：

```bash
uv run python -m pytest hive/tests -q
# 预期：29 passed
```

---

## 3. 正式压测（有 GPU 的机器）

### 3.1 起服务

以 vLLM + Qwen3-8B 为例（参数按显存调整）：

```bash
vllm serve Qwen/Qwen3-8B \
  --served-model-name qwen3-8b \
  --max-model-len 8192 \
  --gpu-memory-utilization 0.90 \
  --enable-prefix-caching \
  --max-num-seqs 16 \
  --max-num-batched-tokens 8192
```

确认服务可用：

```bash
curl -s http://127.0.0.1:8000/v1/models | head
```

### 3.2 先跑一次冒烟

```bash
uv run python -m hive.bench.loadgen \
  --base-url http://127.0.0.1:8000/v1 \
  --model qwen3-8b \
  --concurrency 2 --requests 4 --max-tokens 64 --prompt-chars 600
```

检查三件事：

1. `token_source` 是否为 `usage`（不是的话看第 6 节）；
2. TTFT 是否明显小于总延迟（否则流式没生效）；
3. 有没有 4xx/5xx（看错误样例）。

### 3.3 并发扫描（M0 的核心）

固定输入/输出规模，只改并发。建议每个并发点至少 100 个请求，
否则 P99 没有统计意义。

```bash
mkdir -p runs/m0

for c in 1 2 4 8 16 32; do
  echo "== concurrency=$c =="
  uv run python -m hive.bench.loadgen \
    --base-url http://127.0.0.1:8000/v1 \
    --model qwen3-8b \
    --concurrency "$c" \
    --requests 200 \
    --max-tokens 128 \
    --prompt-chars 800 \
    --slo-ttft-ms 2000 \
    --output "runs/m0/c${c}.json" \
    --markdown "runs/m0/c${c}.md"
done
```

> 建议：每轮之间停 10 秒，让引擎的 KV 缓存和批处理队列回到稳态。

### 3.4 至少再跑两组负载

并发扫描回答"能扛多少"，下面两组回答"不同形状的负载表现如何"：

| 负载 | 参数 | 关注点 |
|---|---|---|
| 短输入短输出 | `--prompt-chars 200 --max-tokens 32` | 调度开销占比最高的场景 |
| 长输入短输出 | `--prompt-chars 4000 --max-tokens 64` | 前缀缓存和 prefill 的影响 |

长输入那组把 `--requests` 降到 50，避免压测本身跑太久。

---

## 4. 指标口径

| 指标 | 定义 | 用途 |
|---|---|---|
| TTFT | 发出请求到第一个非空 content 片段 | 交互体验；找拐点 |
| TPOT | `(总耗时 - TTFT) / (输出 token 数 - 1)` | 解码速度；判断批处理是否拖慢 |
| Goodput | 成功且 TTFT ≤ SLO 的请求数 | 真实有效吞吐 |
| 输出吞吐 | 输出 token 总数 / 墙钟秒 | 引擎容量 |
| 成功率 | 成功数 / 计划请求数 | 是否超过容量或触发限流 |

注意：

- **非流式**模式下 TTFT 等于总耗时，报告里仍会写，但不能拿来判断拐点；
- 报告里 `token_source=estimated` 表示服务端没给 usage，token 数是估算的，
  吞吐只能看趋势，不能当精确值；
- 所有数字都绑定"模型 + 量化方式 + 引擎版本 + 显卡"，换任何一项都要重测。

---

## 5. 怎么读结果

### 5.1 找 TTFT 拐点

把每个并发点的 P95 TTFT 画成折线（或直接看表格）：

```
并发    1     2     4     8     16    32
P95   ...   ...   ...   ...   ...   ...
```

- 前段平坦、后段突然上翘 → 上翘前一个点就是**可接受的最大并发**；
- 一直线性上升 → 从 1 开始就已经在排队，检查 `--max-num-seqs` 是否太小；
- 曲线抖动很大 → 样本太少或机器有其它负载，加大 `--requests` 重测。

### 5.2 找吞吐平台

输出吞吐（tokens/s）随并发上升，直到某个点不再增长：

- 平台出现 → 引擎已经饱和，再并发只会涨延迟；
- 平台对应的并发 → 填入 `AdmissionConfig.max_inflight` 的起点；
- 平台高度 → 决定"一台机器能服务多少个 agent"。

### 5.3 把数字填进内核配置

| 内核参数 | 从哪来 | 初始取值建议 |
|---|---|---|
| `AdmissionConfig.max_inflight` | 吞吐平台对应的并发 | 平台的 80%，留余量 |
| `BatchConfig.max_batch_size` | 与引擎 `--max-num-seqs` 对齐 | 不超过它 |
| `BatchConfig.max_batch_tokens` | 与 `--max-num-batched-tokens` 对齐 | 不超过它 |
| `BatchConfig.max_wait_ms` | P95 TTFT 预算的 5% 以内 | 50ms |
| `AdmissionConfig.min_free_kv_blocks` | 引擎 KV 总量 × 10% | 先估，后续按 `/metrics` 校准 |

> 这些是起点，不是结论。M1 接上真实调度后要重新扫一遍。

### 5.4 记录模板

把每次结果填进 `runs/m0/summary.md`（自己建），格式建议：

| 并发 | 成功率 | TTFT P95 (ms) | TPOT 均值 (ms) | 输出吞吐 (tok/s) | Goodput |
|---|---|---|---|---|---|
| 1 | | | | | |
| 2 | | | | | |
| 4 | | | | | |
| 8 | | | | | |
| 16 | | | | | |
| 32 | | | | | |

---

## 6. 常见问题

**Q1：`token_source=estimated`，吞吐不准**

服务端没有返回 usage。检查：

- vLLM 是否支持 `stream_options.include_usage`（新版本支持）；
- 若后端不支持，压测时加 `--no-usage`，报告会明确标为估算；
- 估算口径：输出按 SSE 块数，输入按字符数/2。

**Q2：大量 HTTP 400**

常见原因：

- `--model` 和服务端 `--served-model-name` 不一致；
- 后端不接受 `stream_options`，加 `--no-usage` 重试；
- `max_tokens` 超过服务端的最大输出限制。

**Q3：TTFT 接近 0**

说明服务端一次性把整段返回了（没有真正流式），或代理层做了缓冲。
检查响应头是否为 `text/event-stream`，以及中间是否有 nginx 之类的缓冲。

**Q4：并发上不去，GPU 利用率却很低**

可能不是引擎的问题：

- 压测机 CPU 打满（urllib 也是要 CPU 的）；
- 网络/代理限速；
- 服务端 `--max-num-seqs` 太小。

先看压测机 `top`，再看引擎日志。

**Q5：想压 AIOS 内核**

当前压测器只支持 OpenAI 兼容接口。AIOS 的 `/query` 需要另写适配层，
计划在 M1 接内核时补；M0 阶段不要混用两套数字。

---

## 7. 下一步

拿到基线后，按顺序做：

1. 把 `max_inflight` / `max_batch_size` 填进 `hive/kernel` 的配置；
2. 用 `AdmissionController` 的单元测试锁住边界；
3. 接真实引擎，重复第 3.3 节的扫描，对比"有调度器 vs 无调度器"；
4. 把结果补进 `docs/research/Cluster-OS-Research-2026-12.md` 的 0.4 节（把"估计"换成实测）。

> 没有基线的优化都是猜测。这张表是后面所有工作的参照系。

---

## 8. 2026-12-07 T4 实测结果与判读

> 本节记录同事在 Tesla T4 上的第一轮正式扫描。原始 `c*.json` / `c*.md`
> 留在测试机上，**没有入库**；需要复算时把它们放进 `runs/m0/`，
> 再跑 `uv run python -m hive.bench.analyze 'runs/m0/c*.json'`。

### 8.1 环境

| 项 | 值 |
|---|---|
| GPU | Tesla T4 15GB，driver 580.196.07 |
| 模型 | `JunHowie/Qwen3-8B-GPTQ-Int4`（服务名 `qwen3-8b`） |
| 引擎 | vLLM 0.10.2，`VLLM_ATTENTION_BACKEND=TRITON_ATTN_VLLM_V1` |
| 引擎上限 | `--max-num-seqs 16`、`--max-num-batched-tokens 8192`、`--max-model-len 8192` |
| KV | 2987 blocks × 16 token/block ≈ 47,792 token |
| 负载 | 闭式固定并发；每点 100 请求；输入约 495 token；输出 128 token；TTFT SLO 2000ms |

### 8.2 结果重算

E2E = TTFT + (输出 token 数 − 1) × TPOT；c=32 的 TTFT 是排队，E2E 用 P95 估算。

| 并发 | 成功率 | TTFT P95 (ms) | TTFT/(c×495) ms/tok | TPOT 均值 (ms) | 输出吞吐 (tok/s) | 请求吞吐 (req/s) | Goodput(TTFT) | E2E@128tok | E2E@600tok |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 100.0% | 66.1 | 0.134 | 24.4 | 40.4 | 0.32 | 100 | 3.2s | 14.7s |
| 2 | 100.0% | 131.2 | 0.133 | 27.3 | 71.7 | 0.56 | 100 | 3.6s | 16.8s |
| 4 | 100.0% | 238.2 | 0.120 | 33.3 | 115.6 | 0.90 | 100 | 4.5s | 20.2s |
| 8 | 100.0% | 461.8 | 0.117 | 47.6 | 157.0 | 1.23 | 100 | 6.5s | 29.0s |
| 16 | 100.0% | 1029.2 | 0.130 | 84.6 | 174.7 | 1.36 | 100 | 11.8s | 51.7s |
| 32 | 100.0% | 11808.8 | 0.746 | 84.9 | 176.0 | 1.37 | 16 | 22.6s | 62.7s |

### 8.2b 分位数补全（2026-12-07 原始 JSON）

只放 P95 会把 c=16 误读成“每个请求都等 1 秒”。把 `c*.json` 里的 P50/P99 摊开：

| 并发 | TTFT 均值 | TTFT P50 | TTFT P95 | TTFT P99 | TPOT 均值 | 总延迟 P50 | 总延迟 P95 | 总延迟 P99 | 输出吞吐 |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 73.7 | 63.9 | 66.1 | 67.1 | 24.4 | 3158.6 | 3182.0 | 3197.4 | 40.4 |
| 2 | 108.0 | 122.3 | 131.2 | 132.2 | 27.3 | 3567.9 | 3592.4 | 3648.5 | 71.7 |
| 4 | 203.1 | 234.2 | 238.2 | 353.2 | 33.3 | 4424.3 | 4471.6 | 4517.7 | 115.6 |
| 8 | 301.7 | 341.4 | 461.8 | 463.4 | 47.6 | 6423.6 | 6500.6 | 6501.4 | 157.0 |
| 16 | 451.7 | 374.1 | 1029.2 | 1030.8 | 84.6 | 11382.1 | 11954.5 | 11955.3 | 174.7 |
| 32 | 9890.6 | 11676.5 | 11808.8 | 11810.2 | 84.9 | 22743.5 | 22844.8 | 22845.7 | 176.0 |

单位：延迟 ms，吞吐 token/s。总延迟对应 128 输出 token。

**P50 纠正了上一版的两处判断：**

- c=16 的稳态 TTFT 是 **374ms**，不是 1s；1s（P95）是首波/尾部的 prefill，
  P95/P50≈2.75。TTFT 的 2s SLO 其实还有大量余量。
- c=32 的均值 9890ms < P50 11676ms，说明分布是“16 个快 + 84 个慢”；
  慢的正好等一个服务周期（11.8s），与 goodput=16 完全吻合。这是引擎队列，
  不是容量。

按 600 输出 token 估算（`TTFT + 599 × TPOT`，同分位对齐）：

| 并发 | E2E@600 P50 | E2E@600 P95 |
|---:|---:|---:|
| 4 | 20.0s | 20.8s |
| 8 | 29.1s | 30.0s |
| 16 | 52.3s | 53.9s |
| 32 | 63.8s | 64.6s |

所以对 600 token 的 sysdoctor 输出：30s 分析 SLO 最多到 c=8，60s 批处理才用 c=16。

### 8.3 三条关键判读

**（1）176 tok/s 是配置上限，不是 T4 的硬件上限。**
`--max-num-seqs 16` 决定 c=32 时引擎只跑 16 路；176.0 与 174.7 的 0.7% 差异是噪声。
所以“吞吐平台在 16”是按配置截出来的，不能直接外推成“T4 最多 16 并发”。
必须把 `--max-num-seqs` 提到 24/32 再扫一遍：短 prompt 的 KV 够
（16×39=624 blocks，32×39=1248 < 2987），若吞吐仍 ~176 才是硬件饱和。

**（2）P95 的 TTFT 不是稳态延迟，是首波/尾部的 prefill。**
`TTFT_P95 / (c×495)` 在 c≤16 时几乎恒定为 0.12–0.13 ms/token，
对应 T4 上约 7.7k–8.3k tok/s 的 prefill 吞吐；但 c=16 的 P50 只有 374ms，
说明 1s 是首波（16 个请求同时冷启动）或尾部，不是每个请求都要等这么久。
c=32 的比值跳到 0.746 ms/token，说明那一点已经不是 prefill，而是引擎队列
（多出的 16 个请求等了整整一个服务周期，11.8s ≈ c=16 的单请求 E2E）。
要测真实稳态 TTFT，必须用 warmup、随机输出长度、泊松到达、错峰启动；
新 `loadgen` 已经支持这四项，见 8.7。

**（3）c=16 的 100% goodput 只对 TTFT≤2s 成立。**
c=16 的单请求 E2E ≈ 11.8s；按 sysdoctor 真实的 600 token 输出算 ≈ 52s。
goodput 必须至少分三档：交互（TTFT≤1s 且 E2E≤6s）、分析（E2E≤30s）、
后台（E2E≤60s）；再加 `dead_work_tokens`（超时后仍在生成的 token）。

### 8.4 KV 没有被这组负载压到

16 × 623 token ≈ 624 blocks，只占 2987 的 21%，free ≈ 2363，
`min_free_kv_blocks=299` 在短 prompt 下**永远不会触发**。
真实 sysdoctor prompt 是 2k–6k token，KV 会先成为瓶颈：

| 输入/输出 | blocks/请求 | 12 路占用 | 剩余（相对 2987） | 结论 |
|---|---:|---:|---:|---|
| 2k/600 | 163 | 1956 | 1031 | 能过 |
| 3k/600 | 225 | 2700 | 287 | 被 299 卡住 |
| 4k/64 | 254 | 3048 | -61 | 最多约 10 路 |
| 8k/64 | 512 | 6144 | -3157 | 最多约 5 路 |

所以 KV 闸门必须改成“按请求长度扣减”：

```
need    = ceil((prompt_tokens + max_tokens) / block_size)
reserve = max(ceil(total_kv_blocks × 5%), ceil(p95_prompt_tokens / block_size))
admit   = free_kv_blocks - need >= reserve
```

### 8.5 参数修正

| 参数 | 第一轮取值 | 修正建议 | 依据 |
|---|---|---|---|
| `max_inflight` | 12 | 分档：total 16，batch/normal ≤12，interactive 保留 4；纯交互用 8 | 12 的价值是“把队列从引擎搬到网关”，不是“80% 平台” |
| `min_free_kv_blocks` | 299 | 按请求长度动态计算；299 只当短 prompt 下限 | 8k 请求单次需要 512 blocks |
| `rate_per_s` / `burst` | 32 / 64 | 改 token 桶，约 760 tok/s / 16k token；或先禁用 | 32 req/s 是实测 1.36 req/s 的 23 倍，等于没限流 |
| `max_batch_size` | 16 | 改成 12（与 batch 在飞上限一致），或显式建模 4 个交互保留位 | 避免调度器以为能发 16、准入只放 12 |
| `max_batch_tokens` | 8192 | 保留，但明确是“提交分组软上限”，执行层不要等一批跑完 | 真实 2k prompt 下 8192 只够 3 个请求 |
| `max_wait_ms` | 50 | 10–20 起步，交互 0；GPU 上 A/B 后再定 | T4 单步 24–85ms，50ms 相当于 0.6–2 步 |
| `--max-num-seqs` | 16 | 扫 8/16/24，确认硬件平台 | 16 可能是配置而非硬件最优 |

> `55b0dbb` 已把 `AdmissionConfig` 默认值设为 12 / 299；本轮新增的
> 分类配额、`total_kv_blocks`、token 桶默认都不启用（填 0），
> 需要按真实 workload 显式打开。

### 8.6 下一轮 GPU 诊断清单

1. **Prefix cache A/B**：c=1/8/16，开/关，记录 `/metrics` 的 prefix hit rate 和服务端 TTFT；
   确认 1s TTFT 是不是 prefill。
2. **长度扫描**：(200/32)、(495/128) 复测、(2000/64)、(4000/64)、(2000/600)、(4000/600)；
   每点记录 KV usage、waiting、running。
3. **引擎上限**：`--max-num-seqs` 8/16/24，`--max-num-batched-tokens` 4096/8192；
   看 176 是否还能涨。
4. **Burst**：32/48 请求同时到达，直打 vLLM；记录 TTFT 分布、waiting、完成时间。
5. **Cancel**：客户端 2s 断开，确认 `num_requests_running` 下降、KV 释放。

> 这五项跑完，`max_inflight` / `min_free_kv_blocks` 才算有实测依据。
> 在那之前，所有参数都只是“有理由的初始值”。

### 8.7 第二轮压测命令（稳态口径）

第一轮的 P95 TTFT 混了“首波/尾部 prefill”和稳态（P50 只有 374ms）。
第二轮必须加 warmup、随机输出长度、共享前缀 + 唯一尾部，
并同时抓 vLLM 的 `/metrics`：

```bash
mkdir -p runs/m0b

uv run python -m hive.bench.loadgen \
  --base-url http://127.0.0.1:8000/v1 \
  --model qwen3-8b \
  --concurrency 16 \
  --requests 200 \
  --warmup 20 \
  --output-len-min 64 \
  --output-len-max 256 \
  --prefix-chars 2000 \
  --unique-tail-chars 400 \
  --slo-ttft-ms 2000 \
  --slo-e2e-ms 30000 \
  --slo-tpot-ms 120 \
  --metrics-url http://127.0.0.1:8000/metrics \
  --raw-out runs/m0b/c16.raw.jsonl \
  --output runs/m0b/c16.json \
  --markdown runs/m0b/c16.md
```

参数含义（改之前先看 `hive/hive/bench/loadgen.py` 的字段注释）：

| 参数 | 作用 | 第二轮建议 |
|---|---|---|
| `--warmup` | 预热 CUDA graph / 前缀缓存，不计入统计 | 20 |
| `--output-len-min/max` | 每请求随机输出长度，打破同步波 | 64–256（贴近真实 agent） |
| `--prefix-chars` | 共享 system/工具说明的长度 | 按真实 prompt 填，先估 2000 |
| `--unique-tail-chars` | 每请求唯一的上下文尾部 | 400（建议 ≥8） |
| `--slo-e2e-ms` | 总延迟 SLO；0 关闭 | 30000（分析类任务） |
| `--slo-tpot-ms` | TPOT SLO；0 关闭 | 120 |
| `--metrics-url` | 抓 vLLM `/metrics` | `http://127.0.0.1:8000/metrics` |
| `--raw-out` | 每请求一行 JSONL，供离线复算 | 每个并发点一份 |

汇总：

```bash
uv run python -m hive.bench.analyze 'runs/m0b/c*.json' \
  --output runs/m0b/summary.md
```

报告里要重点看四个新数字：

1. `goodput_all`：TTFT + E2E + TPOT 全部达标的请求数；
2. `dead_work_tokens`：超时后仍在生成的 token，准入控制要消灭的就是它；
3. `client_wait_ms`：客户端线程池排队，不能算到服务端头上；
4. `prefix_cache_hit_rate`：前缀缓存是否真的生效。

如果 `prefix_cache_hit_rate` 仍然接近 0，先查引擎是否开了前缀缓存、
以及压测的共享前缀是否真的逐字节相同，再讨论 `max_inflight`。

### 8.8 网关 A/B（M1，先冒烟再压测）

网关有两种模式：

- 默认（准入模式）：超额直接 429；
- `--queue`（队列版）：先排队，能赶上 deadline 就等，赶不上才 429。

A/B 的重点是“过载时是否保护了引擎和交互请求”，不是“低载吞吐能涨多少”。

```bash
# 终端 A：网关（先跑准入模式，再跑队列版）
uv run python -m hive.gateway.server \
  --port 8100 \
  --upstream-base-url http://127.0.0.1:8000/v1 \
  --metrics-url http://127.0.0.1:8000/metrics \
  --max-inflight 12 --min-free-kv-blocks 299 --total-kv-blocks 2987

# 队列版：额外加 --queue
uv run python -m hive.gateway.server \
  --port 8100 \
  --upstream-base-url http://127.0.0.1:8000/v1 \
  --metrics-url http://127.0.0.1:8000/metrics \
  --max-inflight 12 --min-free-kv-blocks 299 --total-kv-blocks 2987 \
  --queue --queue-max-wait-ms 30000 --queue-estimated-service-s 12

# 终端 B：直连 vs 网关，只改 base-url
uv run python -m hive.bench.loadgen --base-url http://127.0.0.1:8000/v1 ...
uv run python -m hive.bench.loadgen --base-url http://127.0.0.1:8100/v1 ...
```

判读：

| 场景 | 直连 | 准入模式 | 队列版 | 看什么 |
|---|---|---|---|---|
| c=16 稳态 | 基线 | 吞吐 ≥97%，TTFT 开销 ≤20ms | 吞吐 ≥95% | 网关不能成为瓶颈 |
| burst 48 | 16 快 + 32 等 | 12 放行 + 36 个 429 | 能赶上 deadline 的排队，其余 429 | 429 延迟 <100ms；队列等待 P95 |
| 混合 12 batch + 4 interactive | interactive 排队 | interactive 走保留位 | interactive 优先出队 | interactive TTFT P95 ≤1s |

mock 对比（8 token × 20ms，`max_inflight=1`，4 并发，8 请求）：

- 准入模式：1 个成功、7 个 429，`loadgen` 成功率 12.5%；
- 队列版：8 个全部成功，队列等待最大 492ms、平均 367ms。

注意：429 不是“失败”，是快速失败。比较 goodput 时必须把
“429 后按 Retry-After 重试”算进去，否则网关会显得比直连差。
队列版也不是越多越好：`queue_estimated_service_s` 估得太小会让请求
在 deadline 后完成（白做），估得太大又会过早拒绝；要用真实 workload 校准。
