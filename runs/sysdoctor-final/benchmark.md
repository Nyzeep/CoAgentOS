# SysDoctor 串行/并行测量

- 问题：服务响应变慢，怀疑 demo-svc 写失败日志并伴随磁盘压力，请诊断根因。
- 成功轮次：serial 3/3，parallel 3/3
- 正确轮次：6/6（正确率 100%）
- serial 平均：11.04s
- parallel 平均：6.10s
- 加速比：1.81x
- 总时间减少：44.8%（赛题要求 ≥20%）

| mode | run | status | correct | duration_s | peak_parallel | trace |
|---|---:|---|---|---:|---:|---|
| serial | 1 | ok | True | 11.09 | 1 | `runs/sysdoctor-final/serial1.jsonl` |
| parallel | 1 | ok | True | 6.00 | 4 | `runs/sysdoctor-final/parallel1.jsonl` |
| serial | 2 | ok | True | 10.99 | 1 | `runs/sysdoctor-final/serial2.jsonl` |
| parallel | 2 | ok | True | 6.05 | 4 | `runs/sysdoctor-final/parallel2.jsonl` |
| serial | 3 | ok | True | 11.05 | 1 | `runs/sysdoctor-final/serial3.jsonl` |
| parallel | 3 | ok | True | 6.24 | 4 | `runs/sysdoctor-final/parallel3.jsonl` |
