# SysDoctor 分层性能剖析

数据来自 `benchmark_parallel.py` 正式 3+3 轮 trace；任务耗时按 `task_start/task_end` 实测窗口计算。

| run | total_s | analyst_wave_s | analyst_sum_s | diagnoser_s | reviewer_s | reporter_s |
|---|---:|---:|---:|---:|---:|---:|
| parallel1 | 1.45 | 0.48 | 1.92 | 0.95 | 0.02 | 0.00 |
| parallel2 | 1.44 | 0.47 | 1.89 | 0.95 | 0.02 | 0.00 |
| parallel3 | 1.44 | 0.47 | 1.89 | 0.95 | 0.02 | 0.00 |
| serial1 | 2.10 | 1.13 | 1.12 | 0.95 | 0.02 | 0.00 |
| serial2 | 2.05 | 1.08 | 1.08 | 0.95 | 0.02 | 0.00 |
| serial3 | 2.05 | 1.08 | 1.08 | 0.95 | 0.02 | 0.00 |


## 优化前后对照

| 指标 | 上一轮正式结果 | 本轮正式结果 |
|---|---:|---:|
| multi 串行均值 | 11.04s | 2.07s |
| multi 并行均值 | 6.10s | 1.45s |
| 并行加速比 | 1.81x | 1.43x |
| 并行时间减少 | 44.8% | 30.0% |
| 正确率 | 100% | 100% |

绝对耗时大幅下降，但加速比下降是符合预期的：Analyst/Diagnoser 的无效 token 被压缩后，
可并行的 Analyst 波次在总耗时中占比变小。本轮优先保证真实性能、质量和稳定性，
30.0% 仍高于赛题要求的 20%，且三轮并行波动只有 1.44–1.45s。

## 模型 token 微基准

- Analyst：completion token 从优化前约 37–79 降到 8–10；当前直连 vLLM 单次约 0.55–0.74s。
- Diagnoser：completion token 从约 55 降到 37；热 cache 直连 vLLM 单次约 0.94s，端到端 trace 中也是约 0.95s，说明 AIOS 调度开销已基本不是瓶颈。
- AIOS 调度器微基准：相对直连 vLLM 的额外开销约 0.03s（c=1）和 0.07s（c=4）。

## 结论

- 串行模式 Analyst sum 约 1.09s，并行模式 Analyst wave 约 0.47–0.48s，说明 4 路并行真实有效，但受 T4 prefill/调度和显存共享影响，波次效率约 2x 而不是理想 4x。
- Diagnoser 是硬依赖串行段，已从优化前约 3.4s 降到约 0.95s；Reviewer 约 0.02s，Reporter 接近 0s。
- Python 编排和 Rust 探针执行在 trace 中已不是可见热点；当前瓶颈仍是端侧模型 prefill/decode。
- 因此本轮不引入额外 Rust 加速层：没有证据表明 Rust 能优化主要耗时，引入跨语言绑定反而增加复杂度和故障面。sysprobe 继续使用现有 Rust 实现。
