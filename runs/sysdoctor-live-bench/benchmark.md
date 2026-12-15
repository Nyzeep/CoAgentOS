# SysDoctor 串行/并行测量

- 问题：服务从昨晚开始很慢，偶尔 502，帮我查一下
- 证据模式：replay（`runs/live-fixture`）
- 成功轮次：serial 3/3，parallel 3/3
- 正确轮次：6/6（正确率 100%）
- 协作结构：8 类智能体，8 对双向交互，7 条自动分配，依赖违例 0
- serial 平均：1.12s
- parallel 平均：0.53s
- 加速比：2.09x
- 总时间减少：52.2%
- 对比图：`runs/sysdoctor-live-bench/serial-vs-parallel.svg`

| mode | run | status | correct | duration_s | peak_parallel | trace | visualization | svg |
|---|---:|---|---|---:|---:|---|---|---|
| serial | 1 | ok | True | 1.11 | 1 | `runs/sysdoctor-live-bench/serial1.jsonl` | `runs/sysdoctor-live-bench/serial1.trace.md` | `runs/sysdoctor-live-bench/serial1.trace.svg` |
| parallel | 1 | ok | True | 0.51 | 4 | `runs/sysdoctor-live-bench/parallel1.jsonl` | `runs/sysdoctor-live-bench/parallel1.trace.md` | `runs/sysdoctor-live-bench/parallel1.trace.svg` |
| serial | 2 | ok | True | 1.12 | 1 | `runs/sysdoctor-live-bench/serial2.jsonl` | `runs/sysdoctor-live-bench/serial2.trace.md` | `runs/sysdoctor-live-bench/serial2.trace.svg` |
| parallel | 2 | ok | True | 0.55 | 4 | `runs/sysdoctor-live-bench/parallel2.jsonl` | `runs/sysdoctor-live-bench/parallel2.trace.md` | `runs/sysdoctor-live-bench/parallel2.trace.svg` |
| serial | 3 | ok | True | 1.12 | 1 | `runs/sysdoctor-live-bench/serial3.jsonl` | `runs/sysdoctor-live-bench/serial3.trace.md` | `runs/sysdoctor-live-bench/serial3.trace.svg` |
| parallel | 3 | ok | True | 0.54 | 4 | `runs/sysdoctor-live-bench/parallel3.jsonl` | `runs/sysdoctor-live-bench/parallel3.trace.md` | `runs/sysdoctor-live-bench/parallel3.trace.svg` |

## 复现命令

```bash
uv run python sysdoctor/eval/benchmark_parallel.py '服务从昨晚开始很慢，偶尔 502，帮我查一下' --repeat 3 --out-dir runs/sysdoctor-live-bench --timeout 180.0 --replay runs/live-fixture --expect proc:9005 --expect disk:/tmp/sysdoctor-composed-fault/mnt --expect port:18080 --expect log:t1
```
