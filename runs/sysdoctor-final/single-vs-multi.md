# single-agent vs multi-agent 对照

| 指标 | single-agent | multi-agent 并行 | multi-agent 串行 |
|---|---:|---:|---:|
| 平均总耗时 | 5.85s | 15.91s | 25.89s |
| 正确率 | 0% | 100% | 100% |
| 关键证据覆盖率 | 67% | 100% | 100% |

- multi 并行相对 multi 串行：1.63x，加速节省时间 38.6%
- multi 并行相对 single 的耗时成本：2.72x；single 更快但本场景正确率为 0%
