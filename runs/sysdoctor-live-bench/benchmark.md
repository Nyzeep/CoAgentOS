# SysDoctor 串行/并行测量

- 问题：服务从昨晚开始很慢，偶尔 502，帮我查一下
- 证据模式：replay（`/home/ubuntu/repos/CoAgentOS/runs/live-fixture`）
- 成功轮次：serial 3/3，parallel 3/3
- 正确轮次：6/6（正确率 100%）
- serial 平均：1.14s
- parallel 平均：0.54s
- 加速比：2.11x
- 总时间减少：52.5%（赛题要求 ≥20%）

| mode | run | status | correct | duration_s | peak_parallel | trace |
|---|---:|---|---|---:|---:|---|
| serial | 1 | ok | True | 1.19 | 1 | `runs/sysdoctor-live-bench/serial1.jsonl` |
| parallel | 1 | ok | True | 0.55 | 4 | `runs/sysdoctor-live-bench/parallel1.jsonl` |
| serial | 2 | ok | True | 1.12 | 1 | `runs/sysdoctor-live-bench/serial2.jsonl` |
| parallel | 2 | ok | True | 0.54 | 4 | `runs/sysdoctor-live-bench/parallel2.jsonl` |
| serial | 3 | ok | True | 1.12 | 1 | `runs/sysdoctor-live-bench/serial3.jsonl` |
| parallel | 3 | ok | True | 0.54 | 4 | `runs/sysdoctor-live-bench/parallel3.jsonl` |
