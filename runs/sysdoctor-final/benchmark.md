# SysDoctor 串行/并行测量

- 问题：服务响应变慢，怀疑 demo-svc 写失败日志并伴随磁盘压力，请诊断根因。
- 成功轮次：serial 3/3，parallel 3/3
- 正确轮次：6/6（正确率 100%）
- serial 平均：22.11s
- parallel 平均：12.08s
- 加速比：1.83x
- 总时间减少：45.4%（赛题要求 ≥20%）

| mode | run | status | correct | duration_s | peak_parallel | trace |
|---|---:|---|---|---:|---:|---|
| serial | 1 | ok | True | 22.15 | 1 | `runs/sysdoctor-final/serial1.jsonl` |
| parallel | 1 | ok | True | 12.05 | 4 | `runs/sysdoctor-final/parallel1.jsonl` |
| serial | 2 | ok | True | 22.11 | 1 | `runs/sysdoctor-final/serial2.jsonl` |
| parallel | 2 | ok | True | 12.06 | 4 | `runs/sysdoctor-final/parallel2.jsonl` |
| serial | 3 | ok | True | 22.07 | 1 | `runs/sysdoctor-final/serial3.jsonl` |
| parallel | 3 | ok | True | 12.12 | 4 | `runs/sysdoctor-final/parallel3.jsonl` |
