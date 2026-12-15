# single-agent 对照（同一真实故障回放）

输入同样是 `runs/live-fixture/`。这里保留两个 single baseline：

- **full**：把资源、磁盘、网络、日志原始探针输出全部放进一个上下文；
- **anomalies**：先复用 sysprobe 的异常索引，只把异常 items 放进一个上下文。这是更友好的 single 版本，因为它已经享受了和领域 Analyst 相同的输入压缩。

| 指标 | single full | single anomalies | multi-agent 并行 | multi-agent 串行 |
|---|---:|---:|---:|---:|
| 平均总耗时 | 无法完成 | 6.49s | 0.54s | 1.14s |
| 正确率 | 0% | 0% | 100% | 100% |
| 关键证据覆盖率 | 0% | 75% | 100% | 100% |
| 输入规模 | 21747 chars | 1550 chars | 按领域拆分 | 按领域拆分 |

## 观察结果

1. full baseline 三轮都在模型入口失败。vLLM 返回：8192 token 上限下，本次请求有 **13509 input tokens**；原始记录见 `full-context-error.txt`。
2. anomalies baseline 能运行，但三轮都漏掉 `log:t1`，只覆盖 3/4 类关键证据。三轮缺失集合均为 `['log:t1']`。
3. anomalies baseline 平均耗时 6.49s，比 multi-agent 并行的 0.54s 慢，且正确率仍为 0%。
4. 这个结果不是说单智能体“理论上不能”做诊断，而是说明在端侧 8B 上下文和真实系统噪音下，单上下文方案很容易先遇到输入规模问题；即使压缩输入，缺少领域隔离和独立审查时也会漏证据。

## 输出文件

- `single-full.json`：完整上下文 single baseline；
- `single-anomalies.json`：异常压缩 single baseline；
- `full-context-error.txt`：上下文超限的模型服务错误记录；
- `../sysdoctor-live-bench/benchmark.json`：同一 fixture 的 multi-agent 串/并行结果。
