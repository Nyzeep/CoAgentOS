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
4. 把结果补进 `docs/Cluster-OS-Research-2026-12.md` 的 0.4 节（把"估计"换成实测）。

> 没有基线的优化都是猜测。这张表是后面所有工作的参照系。
