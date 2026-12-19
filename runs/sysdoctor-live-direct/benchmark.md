# SysDoctor 串行/并行测量

- 问题：服务从昨晚开始很慢，偶尔 502，帮我查一下
- 证据模式：live（实时探针），日志窗口 `5m`
- 成功轮次：serial 3/3，parallel 3/3
- 正确轮次：6/6（正确率 100%）
- 协作结构：8 类智能体，8 对双向交互，7 条自动分配，依赖违例 0
- serial 平均：2.38s
- parallel 平均：1.16s
- 加速比：2.05x
- 总时间减少：51.3%
- 对比图：`runs/sysdoctor-live-direct/serial-vs-parallel.svg`

| mode | run | status | correct | duration_s | peak_parallel | trace | visualization | svg |
|---|---:|---|---|---:|---:|---|---|---|
| serial | 1 | ok | True | 2.48 | 1 | `runs/sysdoctor-live-direct/serial1.jsonl` | `runs/sysdoctor-live-direct/serial1.trace.md` | `runs/sysdoctor-live-direct/serial1.trace.svg` |
| parallel | 1 | ok | True | 1.24 | 4 | `runs/sysdoctor-live-direct/parallel1.jsonl` | `runs/sysdoctor-live-direct/parallel1.trace.md` | `runs/sysdoctor-live-direct/parallel1.trace.svg` |
| serial | 2 | ok | True | 2.35 | 1 | `runs/sysdoctor-live-direct/serial2.jsonl` | `runs/sysdoctor-live-direct/serial2.trace.md` | `runs/sysdoctor-live-direct/serial2.trace.svg` |
| parallel | 2 | ok | True | 1.18 | 4 | `runs/sysdoctor-live-direct/parallel2.jsonl` | `runs/sysdoctor-live-direct/parallel2.trace.md` | `runs/sysdoctor-live-direct/parallel2.trace.svg` |
| serial | 3 | ok | True | 2.32 | 1 | `runs/sysdoctor-live-direct/serial3.jsonl` | `runs/sysdoctor-live-direct/serial3.trace.md` | `runs/sysdoctor-live-direct/serial3.trace.svg` |
| parallel | 3 | ok | True | 1.07 | 4 | `runs/sysdoctor-live-direct/parallel3.jsonl` | `runs/sysdoctor-live-direct/parallel3.trace.md` | `runs/sysdoctor-live-direct/parallel3.trace.svg` |

## 复现命令

```bash
uv run python sysdoctor/eval/benchmark_parallel.py '服务从昨晚开始很慢，偶尔 502，帮我查一下' --repeat 3 --out-dir runs/sysdoctor-live-direct --timeout 180.0 --log-since 5m --expect proc:29221 --expect disk:/tmp/sysdoctor-composed-fault/mnt --expect port:18080 --expect log:t1
```
