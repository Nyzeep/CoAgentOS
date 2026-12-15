# 多场景正确性矩阵

每个场景都使用真实注入后录制的 sysprobe 回放；`composed` 使用仓库已归档的真实组合故障回放。
矩阵连续运行且各场景输入长度不同，表内耗时只用于冒烟观察；正式性能数字以 sysdoctor-live-bench 为准。

- 场景数：5
- 正确场景：5/5

| scenario | status | correct | duration_s | peak_parallel | root_causes | expected evidence | visualization | svg |
|---|---|---:|---:|---:|---:|---|---|---|
| composed | ok | PASS | 0.65 | 4 | 1 | `proc:9005,disk:/tmp/sysdoctor-composed-fault/mnt,port:18080,log:t1` | `runs/scenario-matrix/composed/trace.md` | `runs/scenario-matrix/composed/trace.svg` |
| resource-log | ok | PASS | 0.33 | 4 | 1 | `proc:20200,log:t1` | `runs/scenario-matrix/resource-log/trace.md` | `runs/scenario-matrix/resource-log/trace.svg` |
| disk-log | ok | PASS | 0.36 | 4 | 1 | `disk:/tmp/sysdoctor-composed-fault/mnt,log:t1` | `runs/scenario-matrix/disk-log/trace.md` | `runs/scenario-matrix/disk-log/trace.svg` |
| network-log | ok | PASS | 0.41 | 4 | 1 | `port:18080,log:t1` | `runs/scenario-matrix/network-log/trace.md` | `runs/scenario-matrix/network-log/trace.svg` |
| normal | ok | PASS | 0.01 | 4 | 0 | `health` | `runs/scenario-matrix/normal/trace.md` | `runs/scenario-matrix/normal/trace.svg` |

## 场景说明
- `composed`：CPU、磁盘、CLOSE_WAIT、错误日志同时存在；报告：`runs/scenario-matrix/composed/report.md`
- `resource-log`：CPU 忙循环 + 错误日志；报告：`runs/scenario-matrix/resource-log/report.md`
- `disk-log`：挂载点写满 + 错误日志；报告：`runs/scenario-matrix/disk-log/report.md`
- `network-log`：CLOSE_WAIT 积压 + 错误日志；报告：`runs/scenario-matrix/network-log/report.md`
- `normal`：无主动故障的负对照；报告：`runs/scenario-matrix/normal/report.md`

## 未通过检查
- 无
