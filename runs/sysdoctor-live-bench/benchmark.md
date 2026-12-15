# SysDoctor 串行/并行测量

- 问题：服务从昨晚开始很慢，偶尔 502，帮我查一下
- 证据模式：replay（`runs/live-fixture`）
- 成功轮次：serial 3/3，parallel 3/3
- 正确轮次：6/6（正确率 100%）
- serial 平均：1.14s
- parallel 平均：0.54s
- 加速比：2.11x
- 总时间减少：52.5%

| mode | run | status | correct | duration_s | peak_parallel | trace | visualization |
|---|---:|---|---|---:|---:|---|---|
| serial | 1 | ok | True | 1.20 | 1 | `runs/sysdoctor-live-bench/serial1.jsonl` | `runs/sysdoctor-live-bench/serial1.trace.md` |
| parallel | 1 | ok | True | 0.54 | 4 | `runs/sysdoctor-live-bench/parallel1.jsonl` | `runs/sysdoctor-live-bench/parallel1.trace.md` |
| serial | 2 | ok | True | 1.10 | 1 | `runs/sysdoctor-live-bench/serial2.jsonl` | `runs/sysdoctor-live-bench/serial2.trace.md` |
| parallel | 2 | ok | True | 0.54 | 4 | `runs/sysdoctor-live-bench/parallel2.jsonl` | `runs/sysdoctor-live-bench/parallel2.trace.md` |
| serial | 3 | ok | True | 1.11 | 1 | `runs/sysdoctor-live-bench/serial3.jsonl` | `runs/sysdoctor-live-bench/serial3.trace.md` |
| parallel | 3 | ok | True | 0.55 | 4 | `runs/sysdoctor-live-bench/parallel3.jsonl` | `runs/sysdoctor-live-bench/parallel3.trace.md` |
