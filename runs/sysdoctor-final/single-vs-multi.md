# single-agent vs multi-agent 对照

| 指标 | single-agent | multi-agent 并行 | multi-agent 串行 |
|---|---:|---:|---:|
| 平均总耗时 | 5.85s | 12.08s | 22.11s |
| 正确率 | 0% | 100% | 100% |
| 关键证据覆盖率 | 67% | 100% | 100% |

- multi 并行相对 multi 串行：1.83x，加速节省时间 45.4%
- multi 并行相对 single 的耗时成本：2.07x；single 更快但本场景正确率为 0%
