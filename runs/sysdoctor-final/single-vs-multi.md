# single-agent vs multi-agent 对照

| 指标 | single-agent | multi-agent 并行 | multi-agent 串行 |
|---|---:|---:|---:|
| 平均总耗时 | 5.53s | 1.45s | 2.07s |
| 正确率 | 0% | 100% | 100% |
| 关键证据覆盖率 | 67% | 100% | 100% |

- multi 并行相对 multi 串行：1.43x，加速节省时间 30.0%
- multi 并行耗时 / single 耗时：0.26x（multi 并行更快）；single 本场景正确率为 0%
- 注意：single 对照仍读取完整原始探针输出，未复用 multi-agent 的 dense 上下文压缩；它用于说明单上下文质量/成本风险，不是极端优化后的 single 上限。
